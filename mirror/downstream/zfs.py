"""Safe sender-side ZFS snapshot and replication primitives."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import MutableMapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


_GENERATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_GUID_RE = re.compile(r"[0-9]+\Z")
_RESUME_TOKEN_MAX_BYTES = 16 * 1024


class ZfsError(RuntimeError):
    """Base error for ZFS replication operations."""


class ZfsCommandError(ZfsError):
    """Raised when a ZFS command exits unsuccessfully."""

    def __init__(self, arguments: list[str], returncode: int, stderr: str):
        super().__init__(f"zfs command failed with exit code {returncode}: {stderr.strip()}")
        self.arguments = arguments
        self.returncode = returncode
        self.stderr = stderr


class ZfsConflictError(ZfsError):
    """Raised when local or remote ZFS state does not match recorded state."""


@dataclass(frozen=True)
class Snapshot:
    """Describe a ZFS snapshot used as a replication generation."""

    name: str
    dataset: str
    guid: str
    creation: int

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Snapshot":
        """Restore a snapshot from persistent state."""
        return cls(
            name=str(value["name"]),
            dataset=str(value["dataset"]),
            guid=validate_guid(value["guid"]),
            creation=int(value["creation"]),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-compatible snapshot state."""
        return asdict(self)


@dataclass(frozen=True)
class Bookmark:
    """Describe a GUID-addressed ZFS bookmark."""

    name: str
    dataset: str
    guid: str


@dataclass(frozen=True)
class TransferPlan:
    """Describe a full, incremental, resumed, or unnecessary ZFS send."""

    kind: str
    target: Snapshot
    source: str | None = None
    resume_token: str | None = field(default=None, repr=False)


def run_zfs(arguments: list[str]) -> str:
    """Run a ZFS command without invoking a shell.

    The caller must run this process under the configured service identity
    or a narrowly delegated ZFS privilege. This module never elevates itself.

    Args:
        arguments: Arguments following the ``zfs`` executable.

    Returns:
        Captured standard output.
    """
    try:
        result = subprocess.run(
            ["zfs", *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            **get_subprocess_identity(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ZfsCommandError(arguments, -1, "metadata command timed out") from exc
    if result.returncode != 0:
        raise ZfsCommandError(arguments, result.returncode, result.stderr)
    return result.stdout


def resolve_dataset(path: Path | str) -> str:
    """Resolve an absolute mount path to its dedicated ZFS filesystem."""
    requested = Path(path)
    if not requested.is_absolute():
        raise ValueError("ZFS package path must be absolute")
    normalized = Path(os.path.normpath(str(requested)))
    matches: list[str] = []
    output = run_zfs(["list", "-H", "-o", "name,mountpoint,mounted", "-t", "filesystem"])
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or fields[2] != "yes" or fields[1] in {"legacy", "none", "-"}:
            continue
        if Path(os.path.normpath(fields[1])) == normalized:
            matches.append(fields[0])
    if len(matches) != 1:
        raise ZfsConflictError(f"expected one dedicated ZFS dataset at {normalized}, found {len(matches)}")
    return validate_dataset(matches[0])


def validate_dataset(dataset: str) -> str:
    """Validate a dataset name for use as a single command argument."""
    if not dataset or dataset.startswith(("/", "-")) or "@" in dataset or "#" in dataset:
        raise ValueError("invalid ZFS filesystem name")
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in dataset):
        raise ValueError("invalid ZFS filesystem name")
    return dataset


def validate_guid(value: object) -> str:
    """Validate and normalize a decimal ZFS GUID."""
    if isinstance(value, bool):
        raise ValueError("invalid ZFS GUID")
    normalized = str(value) if value is not None else ""
    if not _GUID_RE.fullmatch(normalized):
        raise ValueError("invalid ZFS GUID")
    return normalized


def get_snapshot(name: str) -> Snapshot:
    """Read and validate a snapshot's GUID and creation time."""
    dataset = get_snapshot_dataset(name)
    output = run_zfs(["get", "-H", "-p", "-o", "property,value", "guid,creation", name])
    properties = dict(line.split("\t", 1) for line in output.splitlines() if "\t" in line)
    guid = validate_guid(properties.get("guid"))
    try:
        creation = int(properties["creation"])
    except (KeyError, ValueError) as exc:
        raise ZfsConflictError(f"snapshot {name} has invalid creation metadata") from exc
    return Snapshot(name=name, dataset=dataset, guid=guid, creation=creation)


def create_snapshot(dataset: str, generation: str, state: MutableMapping[str, Any]) -> Snapshot:
    """Create and record one Mirror.py-managed snapshot."""
    dataset = validate_dataset(dataset)
    if not _GENERATION_RE.fullmatch(generation):
        raise ValueError("invalid ZFS generation name")
    name = f"{dataset}@mirrorpy-{generation}"
    if find_managed_object(state, "snapshots", name) is not None:
        raise ZfsConflictError(f"snapshot is already recorded: {name}")
    pending = get_state_section(state, "pending_snapshots")
    pending[name] = {"name": name, "dataset": dataset, "managed": True}
    try:
        run_zfs(["snapshot", name])
    except Exception:
        del pending[name]
        raise
    try:
        snapshot = get_snapshot(name)
    except Exception:
        # Ownership is ambiguous until the GUID can be read. Keep the pending
        # record for explicit reconciliation and never destroy automatically.
        raise
    get_state_section(state, "snapshots")[snapshot.guid] = {
        **snapshot.to_dict(),
        "managed": True,
    }
    del pending[name]
    return snapshot


def adopt_received_snapshot(dataset: str, guid: str, state: MutableMapping[str, Any]) -> Snapshot:
    """Record a verified received snapshot as a managed relay generation.

    Args:
        dataset: Dedicated receive dataset.
        guid: Expected received snapshot GUID.
        state: Mutable persistent state representation.

    Returns:
        Verified received snapshot.
    """
    dataset = validate_dataset(dataset)
    guid = validate_guid(guid)
    output = run_zfs(["list", "-H", "-p", "-o", "name,guid,creation", "-t", "snapshot", "-d", "1", dataset])
    matching: list[Snapshot] = []
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            raise ZfsConflictError("invalid ZFS snapshot list output")
        name, current_guid, creation_value = fields
        if get_snapshot_dataset(name) != dataset or validate_guid(current_guid) != guid:
            continue
        matching.append(Snapshot(name, dataset, guid, int(creation_value)))
    if len(matching) != 1:
        raise ZfsConflictError(f"expected one received snapshot with GUID {guid}, found {len(matching)}")
    existing = get_state_section(state, "snapshots").get(guid)
    if existing is not None:
        verify_managed_record(existing, matching[0].name, dataset, guid, "snapshot")
    else:
        get_state_section(state, "snapshots")[guid] = {**matching[0].to_dict(), "managed": True, "received": True}
    return matching[0]


def protect_snapshot(snapshot: Snapshot, job_id: str, state: MutableMapping[str, Any], base_guid: str | None = None) -> str:
    """Hold a snapshot and record its transfer job reference."""
    validate_identifier(job_id, "ZFS job ID")
    if base_guid is not None:
        base_guid = validate_guid(base_guid)
    verify_managed_snapshot(snapshot, state)
    jobs = get_state_section(state, "jobs")
    if job_id in jobs:
        raise ZfsConflictError(f"ZFS job is already protected: {job_id}")
    tag = get_hold_tag(job_id)
    run_zfs(["hold", tag, snapshot.name])
    base_name: str | None = None
    if base_guid is not None:
        base_record = get_state_section(state, "snapshots").get(base_guid)
        if isinstance(base_record, dict) and base_record.get("dataset") == snapshot.dataset:
            base_name = str(base_record.get("name"))
            verify_managed_record(base_record, base_name, snapshot.dataset, base_guid, "snapshot")
            try:
                run_zfs(["hold", tag, base_name])
            except Exception:
                run_zfs(["release", tag, snapshot.name])
                raise
    jobs[job_id] = {
        "dataset": snapshot.dataset,
        "target_guid": snapshot.guid,
        "target_name": snapshot.name,
        "base_guid": base_guid,
        "base_name": base_name,
        "hold_tag": tag,
    }
    return tag


def release_snapshot(snapshot: Snapshot, job_id: str, state: MutableMapping[str, Any]) -> None:
    """Release one job's snapshot hold after checking its identity."""
    jobs = get_state_section(state, "jobs")
    record = jobs.get(job_id)
    if not isinstance(record, dict) or record.get("target_guid") != snapshot.guid or record.get("target_name") != snapshot.name:
        raise ZfsConflictError(f"snapshot is not protected by job {job_id}")
    tag = str(record["hold_tag"])
    base_name = record.get("base_name")
    if base_name is not None:
        release_hold(str(base_name), tag)
    release_hold(snapshot.name, tag)
    del jobs[job_id]


def ensure_bookmark(snapshot: Snapshot, route_id: str, state: MutableMapping[str, Any]) -> Bookmark:
    """Create or reference the GUID bookmark for a confirmed downstream."""
    validate_identifier(route_id, "downstream route ID")
    verify_managed_snapshot(snapshot, state)
    name = f"{snapshot.dataset}#mirrorpy-{snapshot.guid}"
    bookmarks = get_state_section(state, "bookmarks")
    record = bookmarks.get(snapshot.guid)
    if record is None:
        pending = get_state_section(state, "pending_bookmarks")
        pending[name] = {"name": name, "dataset": snapshot.dataset, "guid": snapshot.guid, "managed": True}
        try:
            run_zfs(["bookmark", snapshot.name, name])
        except Exception:
            del pending[name]
            raise
        bookmark = get_bookmark(name)
        if bookmark.guid != snapshot.guid:
            raise ZfsConflictError(f"bookmark GUID does not match snapshot: {name}")
        record = {"name": name, "dataset": snapshot.dataset, "guid": snapshot.guid, "managed": True, "references": []}
        bookmarks[snapshot.guid] = record
        del pending[name]
    else:
        verify_managed_record(record, name, snapshot.dataset, snapshot.guid, "bookmark")
        bookmark = get_bookmark(name)
    if bookmark.guid != snapshot.guid:
        raise ZfsConflictError("on-disk bookmark changed")
    references = record.setdefault("references", [])
    if not isinstance(references, list):
        raise ZfsConflictError(f"bookmark references are invalid: {name}")
    if route_id not in references:
        references.append(route_id)
    return bookmark


def release_bookmark_reference(dataset: str, guid: str, route_id: str, state: MutableMapping[str, Any]) -> None:
    """Release one downstream's reference to a shared GUID bookmark."""
    dataset = validate_dataset(dataset)
    guid = validate_guid(guid)
    validate_identifier(route_id, "downstream route ID")
    record = get_state_section(state, "bookmarks").get(guid)
    verify_managed_record(record, f"{dataset}#mirrorpy-{guid}", dataset, guid, "bookmark")
    references = record.get("references")
    if not isinstance(references, list) or route_id not in references:
        raise ZfsConflictError(f"route does not reference bookmark: {route_id}")
    references.remove(route_id)


def register_bookmark_base(dataset: str, guid: str, job_id: str, state: MutableMapping[str, Any]) -> None:
    """Durably reference a bookmark base for a transfer job."""
    dataset = validate_dataset(dataset)
    guid = validate_guid(guid)
    validate_identifier(job_id, "ZFS job ID")
    bookmark = get_state_section(state, "bookmarks").get(guid)
    verify_managed_record(bookmark, f"{dataset}#mirrorpy-{guid}", dataset, guid, "bookmark")
    jobs = get_state_section(state, "jobs")
    record = jobs.get(job_id)
    if not isinstance(record, dict) or record.get("dataset") != dataset:
        raise ZfsConflictError(f"target snapshot is not protected by job {job_id}")
    record["base_guid"] = guid


def plan_transfer(dataset: str, target: Snapshot, receiver_guid: str | None, state: MutableMapping[str, Any], resume_token: str | None = None, resume_base_guid: str | None = None, resume_target_guid: str | None = None) -> TransferPlan:
    """Plan a safe full, incremental, resumed, or unnecessary send."""
    dataset = validate_dataset(dataset)
    if target.dataset != dataset:
        raise ZfsConflictError("target snapshot belongs to another dataset")
    verify_managed_snapshot(target, state)
    if receiver_guid is not None:
        receiver_guid = validate_guid(receiver_guid)
    if resume_token is not None:
        validate_resume_token(resume_token)
        expected_base = validate_guid(resume_base_guid) if resume_base_guid is not None else None
        expected_target = validate_guid(resume_target_guid)
        if expected_target != target.guid or expected_base != receiver_guid:
            raise ZfsConflictError("resume token metadata does not match the selected transfer")
        token_dataset, token_base, token_target = inspect_resume_token(resume_token)
        if token_dataset != dataset or token_base != receiver_guid or token_target != target.guid:
            raise ZfsConflictError("resume token does not match the selected transfer")
        return TransferPlan(kind="resume", target=target, resume_token=resume_token)
    if receiver_guid == target.guid:
        return TransferPlan(kind="noop", target=target)
    if receiver_guid is None:
        return TransferPlan(kind="full", target=target)
    source = find_incremental_source(dataset, receiver_guid, state)
    if source is None:
        raise ZfsConflictError(f"no managed incremental base matches receiver GUID {receiver_guid}")
    return TransferPlan(kind="incremental", target=target, source=source)


def build_send_command(plan: TransferPlan) -> list[str]:
    """Build a shell-free ``zfs send`` command for a transfer plan."""
    if plan.kind == "full":
        return ["zfs", "send", plan.target.name]
    if plan.kind == "incremental" and plan.source is not None:
        return ["zfs", "send", "-i", plan.source, plan.target.name]
    if plan.kind == "resume" and plan.resume_token is not None:
        return ["zfs", "send", "-t", plan.resume_token]
    if plan.kind == "noop":
        return []
    raise ValueError("incomplete ZFS transfer plan")


def cleanup_snapshots(dataset: str, keep: int, state: MutableMapping[str, Any]) -> list[str]:
    """Delete unprotected managed snapshots outside the retention window.

    The caller must serialize this function with job registration. It never
    uses recursive, forced, or deferred destruction.
    """
    dataset = validate_dataset(dataset)
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise ValueError("ZFS snapshot retention must be a positive integer")
    snapshots = list_managed_snapshots(dataset, state)
    retained_guids = {snapshot.guid for snapshot in snapshots[-keep:]}
    protected_guids = get_protected_guids(state)
    deleted: list[str] = []
    for snapshot in snapshots:
        if snapshot.guid in retained_guids or snapshot.guid in protected_guids:
            continue
        if list_holds(snapshot.name) or get_clones(snapshot.name):
            continue
        current = get_snapshot(snapshot.name)
        if current.guid != snapshot.guid:
            raise ZfsConflictError(f"snapshot changed before cleanup: {snapshot.name}")
        run_zfs(["destroy", snapshot.name])
        del get_state_section(state, "snapshots")[snapshot.guid]
        deleted.append(snapshot.name)
    return deleted


def cleanup_bookmarks(dataset: str, state: MutableMapping[str, Any]) -> list[str]:
    """Delete unreferenced managed bookmarks that no active job needs."""
    dataset = validate_dataset(dataset)
    bookmarks = get_state_section(state, "bookmarks")
    protected_guids = get_protected_guids(state)
    deleted: list[str] = []
    for guid, record in list(bookmarks.items()):
        if not isinstance(record, dict) or record.get("dataset") != dataset:
            continue
        name = f"{dataset}#mirrorpy-{guid}"
        verify_managed_record(record, name, dataset, guid, "bookmark")
        references = record.get("references")
        if not isinstance(references, list):
            raise ZfsConflictError(f"bookmark references are invalid: {name}")
        if references or guid in protected_guids:
            continue
        current = get_bookmark(name)
        if current.guid != guid:
            raise ZfsConflictError(f"bookmark changed before cleanup: {name}")
        run_zfs(["destroy", name])
        del bookmarks[guid]
        deleted.append(name)
    return deleted


def get_bookmark(name: str) -> Bookmark:
    """Read and validate a bookmark GUID."""
    if name.count("#") != 1 or "@" in name:
        raise ValueError("invalid ZFS bookmark name")
    dataset, bookmark = name.split("#", 1)
    dataset = validate_dataset(dataset)
    if not bookmark:
        raise ValueError("invalid ZFS bookmark name")
    output = run_zfs(["get", "-H", "-p", "-o", "value", "guid", name])
    return Bookmark(name=name, dataset=dataset, guid=validate_guid(output.strip()))


def list_managed_snapshots(dataset: str, state: MutableMapping[str, Any]) -> list[Snapshot]:
    """List current managed snapshots in creation order."""
    output = run_zfs(["list", "-H", "-p", "-o", "name,guid,creation", "-t", "snapshot", "-d", "1", "-s", "createtxg", dataset])
    recorded = get_state_section(state, "snapshots")
    snapshots: list[Snapshot] = []
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            raise ZfsConflictError("invalid ZFS snapshot list output")
        name, guid, creation_value = fields
        if get_snapshot_dataset(name) != dataset:
            continue
        guid = validate_guid(guid)
        record = recorded.get(guid)
        if not isinstance(record, dict) or not record.get("managed"):
            continue
        verify_managed_record(record, name, dataset, guid, "snapshot")
        try:
            creation = int(creation_value)
        except ValueError as exc:
            raise ZfsConflictError(f"snapshot {name} has invalid creation metadata") from exc
        snapshots.append(Snapshot(name=name, dataset=dataset, guid=guid, creation=creation))
    return snapshots


def list_holds(snapshot_name: str) -> set[str]:
    """List all ZFS hold tags on a snapshot."""
    output = run_zfs(["holds", "-H", snapshot_name])
    return {fields[1] for line in output.splitlines() if len(fields := line.split("\t")) >= 2}


def release_hold(snapshot_name: str, tag: str) -> None:
    """Release a hold idempotently after verifying that it still exists."""
    if tag in list_holds(snapshot_name):
        run_zfs(["release", tag, snapshot_name])


def get_clones(snapshot_name: str) -> set[str]:
    """List clones dependent on a snapshot."""
    value = run_zfs(["get", "-H", "-o", "value", "clones", snapshot_name]).strip()
    return set() if value in {"", "-"} else {item for item in value.split(",") if item}


def find_incremental_source(dataset: str, guid: str, state: MutableMapping[str, Any]) -> str | None:
    """Find a managed snapshot or bookmark with a matching GUID."""
    bookmark_record = get_state_section(state, "bookmarks").get(guid)
    if isinstance(bookmark_record, dict) and bookmark_record.get("dataset") == dataset:
        name = bookmark_record.get("name")
        verify_managed_record(bookmark_record, name, dataset, guid, "bookmark")
        if get_bookmark(str(name)).guid == guid:
            return str(name)
    snapshot_record = get_state_section(state, "snapshots").get(guid)
    if isinstance(snapshot_record, dict) and snapshot_record.get("dataset") == dataset:
        name = snapshot_record.get("name")
        verify_managed_record(snapshot_record, name, dataset, guid, "snapshot")
        if get_snapshot(str(name)).guid == guid:
            return str(name)
    return None


def get_state_section(state: MutableMapping[str, Any], key: str) -> MutableMapping[str, Any]:
    """Get or initialize one mapping section in mutable ZFS state."""
    section = state.setdefault(key, {})
    if not isinstance(section, MutableMapping):
        raise ZfsConflictError(f"ZFS state section is not a mapping: {key}")
    return section


def find_managed_object(state: MutableMapping[str, Any], section_name: str, name: str) -> dict[str, Any] | None:
    """Find a managed state object by its full ZFS name."""
    for record in get_state_section(state, section_name).values():
        if isinstance(record, dict) and record.get("managed") and record.get("name") == name:
            return record
    return None


def verify_managed_snapshot(snapshot: Snapshot, state: MutableMapping[str, Any]) -> None:
    """Verify that current and recorded snapshot identities match."""
    record = get_state_section(state, "snapshots").get(snapshot.guid)
    verify_managed_record(record, snapshot.name, snapshot.dataset, snapshot.guid, "snapshot")
    if get_snapshot(snapshot.name).guid != snapshot.guid:
        raise ZfsConflictError(f"snapshot GUID changed: {snapshot.name}")


def verify_managed_record(record: object, name: object, dataset: str, guid: str, kind: str) -> None:
    """Verify one recorded managed ZFS object's identity."""
    if not isinstance(record, dict) or not record.get("managed"):
        raise ZfsConflictError(f"{kind} is not recorded as Mirror.py-managed: {name}")
    if record.get("name") != name or record.get("dataset") != dataset or record.get("guid") != guid:
        raise ZfsConflictError(f"recorded {kind} identity does not match: {name}")


def get_protected_guids(state: MutableMapping[str, Any]) -> set[str]:
    """Collect GUIDs protected by active or unresolved jobs."""
    protected: set[str] = set()
    for record in get_state_section(state, "jobs").values():
        if not isinstance(record, dict):
            raise ZfsConflictError("ZFS job record is invalid")
        for key in ("target_guid", "base_guid"):
            if record.get(key) is not None:
                protected.add(validate_guid(record[key]))
    for value in state.get("published_guids", []):
        protected.add(validate_guid(value))
    if state.get("receive_base_guid") is not None:
        protected.add(validate_guid(state["receive_base_guid"]))
    return protected


def get_snapshot_dataset(name: str) -> str:
    """Validate a full snapshot name and return its dataset."""
    if name.count("@") != 1 or "#" in name:
        raise ValueError("invalid ZFS snapshot name")
    dataset, snapshot = name.split("@", 1)
    validate_dataset(dataset)
    if not snapshot or any(character.isspace() or ord(character) < 32 for character in snapshot):
        raise ValueError("invalid ZFS snapshot name")
    return dataset


def validate_identifier(value: str, label: str) -> str:
    """Validate a bounded identifier stored in persistent state."""
    if not isinstance(value, str) or not value or len(value.encode()) > 512:
        raise ValueError(f"invalid {label}")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"invalid {label}")
    return value


def validate_resume_token(token: str) -> str:
    """Validate the size and transport safety of an opaque resume token."""
    if not isinstance(token, str) or not token or len(token.encode()) > _RESUME_TOKEN_MAX_BYTES:
        raise ValueError("invalid ZFS resume token")
    if any(ord(character) < 33 or ord(character) > 126 for character in token):
        raise ValueError("invalid ZFS resume token")
    return token


def inspect_resume_token(token: str) -> tuple[str, str | None, str]:
    """Decode and validate a resume token with the local ZFS implementation.

    Args:
        token: Untrusted opaque token returned by the receiver.

    Returns:
        Source dataset, optional base GUID, and target GUID encoded in the
        token. GUIDs are normalized to decimal strings.
    """
    validate_resume_token(token)
    try:
        result = subprocess.run(
            ["zfs", "send", "-nvt", token],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            **get_subprocess_identity(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ZfsConflictError("resume token inspection timed out") from exc
    if result.returncode != 0:
        raise ZfsConflictError("ZFS rejected the resume token")
    diagnostic = f"{result.stdout}\n{result.stderr}"
    toname = get_token_field(diagnostic, "toname")
    fromguid_value = get_optional_token_field(diagnostic, "fromguid")
    fromguid = parse_token_guid(fromguid_value) if fromguid_value is not None else "0"
    toguid = parse_token_guid(get_token_field(diagnostic, "toguid"))
    dataset = get_snapshot_dataset(toname)
    return dataset, None if fromguid == "0" else fromguid, toguid


def get_token_field(diagnostic: str, name: str) -> str:
    """Read one unambiguous field from verbose token diagnostics."""
    matches = re.findall(rf"^\s*{re.escape(name)}\s*=\s*(\S+)\s*$", diagnostic, re.MULTILINE)
    if len(matches) != 1:
        raise ZfsConflictError(f"resume token is missing unambiguous {name} metadata")
    return matches[0]


def get_optional_token_field(diagnostic: str, name: str) -> str | None:
    """Read one optional, unambiguous token field."""
    matches = re.findall(rf"^\s*{re.escape(name)}\s*=\s*(\S+)\s*$", diagnostic, re.MULTILINE)
    if len(matches) > 1:
        raise ZfsConflictError(f"resume token has ambiguous {name} metadata")
    return matches[0] if matches else None


def parse_token_guid(value: str) -> str:
    """Normalize a hexadecimal or decimal token GUID."""
    try:
        parsed = int(value, 0)
    except ValueError as exc:
        raise ZfsConflictError("resume token contains an invalid GUID") from exc
    if parsed < 0 or parsed >= 2**64:
        raise ZfsConflictError("resume token contains an invalid GUID")
    return str(parsed)


def get_hold_tag(job_id: str) -> str:
    """Build a fixed-size non-secret hold tag from a job ID."""
    return f"mirrorpy:{hashlib.sha256(job_id.encode()).hexdigest()[:24]}"


def get_subprocess_identity() -> dict[str, int | list[int]]:
    """Drop root-run metadata commands to the configured service identity."""
    if os.geteuid() != 0:
        return {}
    try:
        import mirror

        uid = mirror.conf.uid
        gid = mirror.conf.gid
    except AttributeError:
        return {}
    if isinstance(uid, bool) or isinstance(gid, bool) or not isinstance(uid, int) or not isinstance(gid, int):
        return {}
    return {"user": uid, "group": gid, "extra_groups": []}
