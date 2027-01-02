"""Conservative retirement of receiver-side ZFS generations."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mirror.downstream.receive import UpstreamPackage


class RetirementError(RuntimeError):
    """Raised when receiver retention configuration is invalid."""


_GUID_RE = re.compile(r"[0-9]{1,20}\Z")
_SNAPSHOT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


def run_command(arguments: list[str]) -> subprocess.CompletedProcess[bytes]:
    """Run one bounded local inspection or cleanup command."""
    try:
        return subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired as exc:
        raise RetirementError("receiver generation retirement command timed out") from exc


def retire_generations(config_path: Path, package: "UpstreamPackage", upstream_id: str, state: MutableMapping[str, Any]) -> list[str]:
    """Record the publication and retire safe generations beyond retention.

    The caller must hold the receiver state and package locks. Unknown or
    inconsistent runtime state makes the affected generation ineligible.

    Args:
        config_path: Main Mirror.py configuration path.
        package: Locally authorized upstream package.
        upstream_id: Authenticated upstream identity.
        state: Per-package receiver state, updated in place.

    Returns:
        GUIDs of fully retired generations.
    """
    keep = load_retention(config_path)
    if package.dataset is None or package.publication_root is None or package.staging_root is None:
        return []
    record_published_generation(package, upstream_id, state)
    generations = state.get("generations")
    if not isinstance(generations, dict) or len(generations) <= keep:
        return []
    if receive_is_resumable(package.dataset):
        return []
    protected = get_protected_guids(state)
    ordered = sorted(
        (
            record for record in generations.values()
            if isinstance(record, dict)
            and isinstance(record.get("published_at"), (int, float))
            and not isinstance(record.get("published_at"), bool)
            and isinstance(record.get("guid"), str)
            and _GUID_RE.fullmatch(record["guid"]) is not None
        ),
        key=lambda record: (record["published_at"], record["guid"]),
    )
    if len(ordered) <= keep:
        return []
    retained = {
        str(record.get("guid"))
        for record in ordered[-keep:]
        if isinstance(record.get("guid"), str)
    }
    retired: list[str] = []
    for record in ordered:
        guid = record.get("guid")
        if not isinstance(guid, str) or guid in retained or guid in protected:
            continue
        if record.get("references"):
            continue
        if retire_generation(package, upstream_id, record):
            generations.pop(guid, None)
            retired.append(guid)
    return retired


def load_retention(config_path: Path) -> int:
    """Read and validate the configured receiver snapshot count."""
    try:
        if config_path.stat().st_size > 1024 * 1024:
            raise RetirementError("main configuration is too large")
        config = json.loads(config_path.read_text(encoding="utf-8"))
        keep = config["settings"].get("zfs_snapshot_keep", 3)
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RetirementError("cannot load receiver retention configuration") from exc
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise RetirementError("settings.zfs_snapshot_keep must be a positive integer")
    return keep


def record_published_generation(package: "UpstreamPackage", upstream_id: str, state: MutableMapping[str, Any]) -> None:
    """Capture all locally selected paths needed to retire a publication."""
    guid = state.get("published_guid")
    snapshot = state.get("received_snapshot")
    archive_value = state.get("archive_path")
    published_root = state.get("published_generation_root")
    if (
        not all(isinstance(value, str) and value for value in (guid, snapshot, archive_value, published_root))
        or _GUID_RE.fullmatch(guid) is None
        or _SNAPSHOT_RE.fullmatch(snapshot) is None
    ):
        return
    descriptor = Path(published_root).parent
    manifest = read_publication_manifest(descriptor)
    archive = Path(archive_value)
    expected_archive = package.staging_root / upstream_id / package.package_id / guid / "archive"
    expected_descriptor = package.publication_root / "generations" / guid
    if archive != expected_archive or descriptor != expected_descriptor:
        return
    if manifest.get("generation") != guid or manifest.get("archive") != str(archive):
        return
    trace_value = manifest.get("trace")
    if trace_value is not None and not isinstance(trace_value, str):
        return
    record = {
        "guid": guid,
        "snapshot": snapshot,
        "snapshot_name": f"{package.dataset}@{snapshot}",
        "descriptor": str(descriptor),
        "publication": manifest,
        "archive_path": str(archive),
        "trace_path": trace_value,
        "trace_generation": str(Path(trace_value).parent) if trace_value is not None else None,
        "published_at": state.get("updated_at", time.time()),
        "references": [],
    }
    generations = state.setdefault("generations", {})
    if not isinstance(generations, dict):
        return
    existing = generations.get(guid)
    if existing is None:
        generations[guid] = record
    elif not same_generation(existing, record):
        existing["retirement_blocked"] = "published generation record changed"


def same_generation(existing: object, current: dict[str, Any]) -> bool:
    """Compare immutable generation identity fields."""
    if not isinstance(existing, dict):
        return False
    keys = (
        "guid", "snapshot", "snapshot_name", "descriptor", "publication",
        "archive_path", "trace_path", "trace_generation",
    )
    return all(existing.get(key) == current.get(key) for key in keys)


def read_publication_manifest(descriptor: Path) -> dict[str, Any]:
    """Read a bounded publication manifest without following a descriptor link."""
    if descriptor.is_symlink() or not descriptor.is_dir():
        return {}
    manifest_path = descriptor / "publication.json"
    try:
        if manifest_path.is_symlink() or manifest_path.stat().st_size > 64 * 1024:
            return {}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(manifest, dict) or set(manifest) != {"version", "generation", "archive", "trace"}:
        return {}
    return manifest if manifest.get("version") == 1 else {}


def receive_is_resumable(dataset: str) -> bool:
    """Return true for active resume state and conservatively for query failure."""
    result = run_command(["zfs", "get", "-H", "-o", "value", "receive_resume_token", dataset])
    if result.returncode != 0:
        return True
    token = result.stdout.decode("utf-8", "replace").strip()
    return token not in {"", "-"}


def get_protected_guids(state: MutableMapping[str, Any]) -> set[str]:
    """Collect current, staged, interrupted, job, and relay references."""
    protected: set[str] = set()
    for key in ("published_guid", "received_guid", "target_guid", "trace_guid"):
        value = state.get(key)
        if isinstance(value, str):
            protected.add(value)
    for section in ("jobs", "relay_references"):
        records = state.get(section, {})
        if not isinstance(records, dict):
            continue
        for record in records.values():
            if isinstance(record, dict):
                for key in ("guid", "target_guid", "base_guid", "snapshot_guid"):
                    value = record.get(key)
                    if isinstance(value, str):
                        protected.add(value)
    return protected


def retire_generation(package: "UpstreamPackage", upstream_id: str, record: MutableMapping[str, Any]) -> bool:
    """Retire one fully verified, unreferenced generation."""
    if record.get("retirement_blocked"):
        return False
    if record.get("unpublished") is True:
        snapshot = record.get("snapshot")
        guid = record["guid"]
        if not isinstance(snapshot, str) or not re.fullmatch(r"mirrorpy-[a-f0-9]{32}", snapshot):
            return False
        descriptor = package.publication_root / "generations" / guid
        staging = package.staging_root / upstream_id / package.package_id / guid
        if any(os.path.lexists(path) for path in (descriptor, staging)):
            return False
        name = f"{package.dataset}@{snapshot}"
        if not verify_snapshot(name, guid) or snapshot_is_protected(name):
            return False
        return run_command(["zfs", "destroy", name]).returncode == 0
    identity = validate_generation_identity(package, upstream_id, record)
    if identity is None:
        return False
    snapshot_name, descriptor, archive, trace, trace_generation = identity
    if not record.get("descriptor_removed") and not verify_descriptor(descriptor, archive, trace, str(record["guid"])):
        return False
    if trace is not None and not record.get("trace_removed") and (
        trace_generation is None or trace.is_symlink() or not trace.is_dir()
        or trace_generation.is_symlink() or not trace_generation.is_dir()
    ):
        return False
    if not record.get("snapshot_destroyed"):
        if not verify_snapshot(snapshot_name, str(record["guid"])):
            return False
        if snapshot_is_protected(snapshot_name):
            return False
        if not unmount_archive(archive, snapshot_name, record):
            return False
        result = run_command(["zfs", "destroy", snapshot_name])
        if result.returncode != 0:
            return False
        record["snapshot_destroyed"] = True
    if not record.get("descriptor_removed"):
        try:
            shutil.rmtree(descriptor)
        except OSError:
            return False
        record["descriptor_removed"] = True
    if trace_generation is not None and not record.get("trace_removed"):
        try:
            shutil.rmtree(trace_generation)
        except OSError:
            return False
        record["trace_removed"] = True
    remove_empty_staging(archive, package.staging_root)
    return True


def validate_generation_identity(package: "UpstreamPackage", upstream_id: str, record: MutableMapping[str, Any]) -> tuple[str, Path, Path, Path | None, Path | None] | None:
    """Resolve paths only when every record matches local configuration."""
    guid = record.get("guid")
    snapshot = record.get("snapshot")
    snapshot_name = record.get("snapshot_name")
    if (
        not all(isinstance(value, str) and value for value in (guid, snapshot, snapshot_name))
        or _GUID_RE.fullmatch(guid) is None
        or _SNAPSHOT_RE.fullmatch(snapshot) is None
    ):
        return None
    if snapshot_name != f"{package.dataset}@{snapshot}":
        return None
    descriptor = Path(str(record.get("descriptor", "")))
    archive = Path(str(record.get("archive_path", "")))
    expected_descriptor = package.publication_root / "generations" / guid
    expected_archive = package.staging_root / upstream_id / package.package_id / guid / "archive"
    if descriptor != expected_descriptor or archive != expected_archive:
        return None
    if not safe_path(package.publication_root, descriptor) or not safe_path(package.staging_root, archive):
        return None
    trace_value = record.get("trace_path")
    trace = Path(trace_value) if isinstance(trace_value, str) else None
    generation_value = record.get("trace_generation")
    trace_generation = Path(generation_value) if isinstance(generation_value, str) else None
    if package.method == "zfs-ftpsync":
        if trace is None or trace_generation is None or package.trace_dataset is None:
            return None
        trace_mountpoint = get_mountpoint(package.trace_dataset)
        if trace_mountpoint is None:
            return None
        expected_trace = trace_mountpoint / "mirrorpy" / upstream_id / package.package_id / guid / "local"
        if trace != expected_trace or trace_generation != expected_trace.parent:
            return None
        if not safe_path(trace_mountpoint, trace_generation):
            return None
    elif trace is not None or trace_generation is not None:
        return None
    return snapshot_name, descriptor, archive, trace, trace_generation


def safe_path(root: Path, target: Path) -> bool:
    """Require containment and reject symlinks in destructive parents."""
    if not root.is_absolute() or not target.is_absolute() or not target.is_relative_to(root):
        return False
    current = root
    if current.is_symlink():
        return False
    for part in target.relative_to(root).parts:
        current /= part
        if current.is_symlink():
            return False
    return True


def get_mountpoint(dataset: str) -> Path | None:
    """Read one configured dataset mountpoint conservatively."""
    result = run_command(["zfs", "get", "-H", "-o", "value", "mountpoint", dataset])
    if result.returncode != 0:
        return None
    value = result.stdout.decode("utf-8", "replace").strip()
    if not value or value in {"-", "legacy", "none"}:
        return None
    path = Path(value)
    return path if path.is_absolute() else None


def verify_snapshot(snapshot_name: str, guid: str) -> bool:
    """Verify the current snapshot name and GUID exactly."""
    result = run_command(["zfs", "list", "-H", "-p", "-o", "name,guid", "-t", "snapshot", snapshot_name])
    return result.returncode == 0 and result.stdout.decode("utf-8", "replace").strip() == f"{snapshot_name}\t{guid}"


def snapshot_is_protected(snapshot_name: str) -> bool:
    """Treat holds, clones, and any inspection failure as protection."""
    holds = run_command(["zfs", "holds", "-H", snapshot_name])
    clones = run_command(["zfs", "get", "-H", "-o", "value", "clones", snapshot_name])
    if holds.returncode != 0 or clones.returncode != 0:
        return True
    return bool(holds.stdout.strip()) or clones.stdout.decode("utf-8", "replace").strip() not in {"", "-"}


def unmount_archive(archive: Path, snapshot_name: str, record: MutableMapping[str, Any]) -> bool:
    """Unmount only an exact private snapshot mount, without force."""
    if record.get("archive_unmounted"):
        return not archive.is_mount()
    if not archive.is_mount():
        return False
    source = run_command(["findmnt", "-n", "-o", "SOURCE", "--target", str(archive)])
    if source.returncode != 0 or source.stdout.decode("utf-8", "replace").strip() != snapshot_name:
        return False
    result = run_command(["umount", "--", str(archive)])
    if result.returncode != 0:
        return False
    record["archive_unmounted"] = True
    return True


def verify_descriptor(descriptor: Path, archive: Path, trace: Path | None, guid: str) -> bool:
    """Verify an old descriptor and ensure it is not the current publication."""
    current = descriptor.parents[1] / "current"
    try:
        if not current.is_symlink() or current.resolve(strict=True) == descriptor.resolve(strict=True):
            return False
    except OSError:
        return False
    manifest = read_publication_manifest(descriptor)
    return manifest == {
        "version": 1,
        "generation": guid,
        "archive": str(archive),
        "trace": str(trace) if trace is not None else None,
    }


def remove_empty_staging(archive: Path, staging_root: Path) -> None:
    """Remove empty Mirror.py staging directories without crossing the root."""
    current = archive
    try:
        root = staging_root.resolve(strict=True)
    except OSError:
        return
    while current != staging_root:
        try:
            if not current.resolve(strict=False).is_relative_to(root):
                return
            current.rmdir()
        except OSError:
            return
        current = current.parent
