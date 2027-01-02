"""Restricted SSH receiver for Mirror.py downstream operations."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator, TextIO

import mirror.config
import mirror.socket.master
from mirror.command.config import _resolve_master_socket

PROTOCOL_NAME = "mirrorpy"
PROTOCOL_VERSION = 1
CAPABILITIES = ("push", "zfs-send", "zfs-incremental", "zfs-resume", "zfs-ftpsync")
MAX_ORIGINAL_COMMAND_BYTES = 16 * 1024
MAX_REQUEST_BYTES = 12 * 1024
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_METHODS = frozenset({"push", "zfs", "zfs-ftpsync"})
_OPS = frozenset({
    "hello", "push", "zfs_state", "zfs_receive", "trace_receive", "publish",
})


class ReceiveError(RuntimeError):
    """Raised when a restricted receiver request cannot be completed."""


@dataclass(frozen=True)
class UpstreamPackage:
    """Locally authorized settings for an upstream package."""

    package_id: str
    method: str
    dataset: str | None = None
    trace_dataset: str | None = None
    publication_root: Path | None = None
    staging_root: Path | None = None
    trace_identity: Mapping[str, str] | None = None


def _require_identifier(value: object, field: str) -> str:
    """Validate a protocol identifier."""
    if not isinstance(value, str) or _IDENTIFIER_RE.fullmatch(value) is None:
        raise ReceiveError(f"invalid {field}")
    return value


def _validate_dataset(value: object, field: str) -> str:
    """Validate a locally configured ZFS dataset name."""
    if not isinstance(value, str) or "/" not in value or value.startswith(("/", "-")):
        raise ReceiveError(f"invalid {field}")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ReceiveError(f"invalid {field}")
    if "@" in value or "#" in value or not re.fullmatch(r"[A-Za-z0-9_.:/-]+", value):
        raise ReceiveError(f"invalid {field}")
    return value


def _require_guid(value: object) -> str:
    """Validate a decimal ZFS GUID."""
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{1,20}", value) is None:
        raise ReceiveError("invalid target_guid")
    return value


def _load_json_object(path: Path, description: str) -> dict:
    """Load a JSON object from a bounded local configuration file."""
    try:
        if path.stat().st_size > 1024 * 1024:
            raise ReceiveError(f"{description} is too large")
        value = mirror.config._read_config(path)
    except FileNotFoundError as exc:
        raise ReceiveError(f"{description} does not exist: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ReceiveError(f"cannot load {description}: {exc}") from exc
    if not isinstance(value, dict):
        raise ReceiveError(f"{description} must contain a JSON object")
    return value


def load_upstream_package(config_path: Path, upstream_id: str, package_id: str) -> UpstreamPackage:
    """Load one authorized upstream package from sibling ``upstreams.json``."""
    _require_identifier(upstream_id, "upstream")
    _require_identifier(package_id, "package")
    config_root = _load_json_object(config_path.with_name("upstreams.json"), "upstream configuration")
    upstream = config_root.get(upstream_id)
    if not isinstance(upstream, dict):
        raise ReceiveError("upstream is not authorized")
    packages = upstream.get("packages")
    if not isinstance(packages, dict):
        raise ReceiveError("upstream packages must be an object")
    raw = packages.get(package_id)
    if not isinstance(raw, dict):
        raise ReceiveError("package is not authorized for this upstream")
    unknown = set(raw) - {
        "method", "dataset", "trace_dataset", "publication_root", "staging_root", "trace_identity",
    }
    if unknown:
        raise ReceiveError(f"unknown package settings: {', '.join(sorted(unknown))}")
    method = raw.get("method", "push")
    if method not in _METHODS:
        raise ReceiveError("invalid package method")
    dataset = None
    trace_dataset = None
    publication_root = None
    staging_root = None
    trace_identity = None
    if method in {"zfs", "zfs-ftpsync"}:
        dataset = _validate_dataset(raw.get("dataset"), "dataset")
        root_value = raw.get("publication_root")
        if not isinstance(root_value, str) or not Path(root_value).is_absolute():
            raise ReceiveError("publication_root must be an absolute path")
        publication_root = Path(root_value)
        staging = raw.get("staging_root")
        if not isinstance(staging, str) or not Path(staging).is_absolute():
            raise ReceiveError("staging_root must be an absolute path")
        staging_root = Path(staging)
        if publication_root == staging_root or publication_root.is_relative_to(staging_root):
            raise ReceiveError("publication_root must not be inside staging_root")
    if method == "zfs-ftpsync":
        trace_dataset = _validate_dataset(raw.get("trace_dataset"), "trace_dataset")
        if trace_dataset == dataset:
            raise ReceiveError("trace_dataset must differ from dataset")
        raw_identity = raw.get("trace_identity")
        if not isinstance(raw_identity, dict):
            raise ReceiveError("zfs-ftpsync requires trace_identity")
        allowed_identity = {
            "mirror_name", "hostname", "upstream", "maintainer", "sponsor",
            "country", "location", "throughput", "architecture_configuration",
        }
        if set(raw_identity) - allowed_identity:
            raise ReceiveError("trace_identity contains unknown fields")
        for required in ("mirror_name", "hostname", "upstream"):
            if not isinstance(raw_identity.get(required), str) or not raw_identity[required]:
                raise ReceiveError(f"trace_identity requires {required}")
        if any(not isinstance(value, str) for value in raw_identity.values()):
            raise ReceiveError("trace_identity values must be strings")
        trace_identity = raw_identity.copy()
    elif raw.get("trace_dataset") is not None:
        raise ReceiveError("trace_dataset requires zfs-ftpsync")
    elif raw.get("trace_identity") is not None:
        raise ReceiveError("trace_identity requires zfs-ftpsync")
    configured_datasets: dict[str, str] = {}
    configured_packages: dict[str, str] = {}
    for configured_upstream, configured in config_root.items():
        if not isinstance(configured, dict) or not isinstance(configured.get("packages"), dict):
            continue
        for configured_package, options in configured["packages"].items():
            if not isinstance(options, dict):
                continue
            prior_upstream = configured_packages.setdefault(configured_package, configured_upstream)
            if prior_upstream != configured_upstream:
                raise ReceiveError(
                    f"package {configured_package} is assigned to both {prior_upstream} and {configured_upstream}"
                )
            for key in ("dataset", "trace_dataset"):
                value = options.get(key)
                if not isinstance(value, str):
                    continue
                owner = f"{configured_upstream}/{configured_package}/{key}"
                prior = configured_datasets.setdefault(value, owner)
                if prior != owner:
                    raise ReceiveError(f"dataset {value} is assigned to both {prior} and {owner}")
    return UpstreamPackage(
        package_id, method, dataset, trace_dataset, publication_root, staging_root, trace_identity,
    )


def decode_request(original_command: str | None) -> dict:
    """Decode and validate an SSH forced-command request envelope."""
    if original_command is None:
        raise ReceiveError("SSH_ORIGINAL_COMMAND is required")
    encoded_command = original_command.encode("utf-8")
    if len(encoded_command) > MAX_ORIGINAL_COMMAND_BYTES:
        raise ReceiveError("SSH_ORIGINAL_COMMAND is too large")
    parts = original_command.split(" ")
    if len(parts) != 2 or parts[0] != PROTOCOL_NAME or not parts[1]:
        raise ReceiveError("unsupported SSH command")
    encoded = parts[1]
    if re.fullmatch(r"[A-Za-z0-9_-]+", encoded) is None:
        raise ReceiveError("invalid request encoding")
    try:
        padding = "=" * (-len(encoded) % 4)
        raw = base64.urlsafe_b64decode(encoded + padding)
        if len(raw) > MAX_REQUEST_BYTES:
            raise ReceiveError("request is too large")
        request = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReceiveError("invalid request payload") from exc
    if not isinstance(request, dict):
        raise ReceiveError("request must be a JSON object")
    unknown = set(request) - {"op", "package", "method", "transfer_id", "target_guid", "base_guid"}
    if unknown:
        raise ReceiveError(f"unknown request fields: {', '.join(sorted(unknown))}")
    op = request.get("op")
    if op not in _OPS:
        raise ReceiveError("unsupported operation")
    if op != "hello":
        _require_identifier(request.get("package"), "package")
    if request.get("base_guid") is not None:
        _require_guid(request["base_guid"])
    for key in ("transfer_id", "target_guid"):
        if key in request:
            _require_guid(request[key]) if key == "target_guid" else _require_identifier(request[key], key)
    return request


def encode_request(request: Mapping[str, object]) -> str:
    """Encode a request for ``SSH_ORIGINAL_COMMAND``."""
    raw = json.dumps(dict(request), separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f"{PROTOCOL_NAME} {base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')}"


def _run_zfs(command: list[str], *, stdin: BinaryIO | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run a ZFS command without invoking a shell."""
    environment = os.environ.copy()
    environment["LC_ALL"] = "C"
    return subprocess.run(
        command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, env=environment,
    )


def query_zfs_state(dataset: str) -> dict:
    """Read receiver state needed to choose full, incremental, or resumed send."""
    exists = _run_zfs(["zfs", "list", "-H", "-o", "name", dataset])
    if exists.returncode != 0:
        detail = exists.stderr.decode("utf-8", "replace")
        if "dataset does not exist" in detail:
            return {"status": "not_initialized", "available": _query_available(dataset)}
        raise ReceiveError("cannot query configured ZFS dataset")
    result = _run_zfs(
        ["zfs", "get", "-H", "-p", "-o", "property,value", "guid,receive_resume_token,available", dataset]
    )
    if result.returncode != 0:
        raise ReceiveError("cannot read configured ZFS dataset state")
    properties: dict[str, str] = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        key, separator, value = line.partition("\t")
        if separator:
            properties[key] = value
    snapshot = _run_zfs(["zfs", "list", "-H", "-t", "snapshot", "-d", "1", "-o", "name,guid", "-s", "createtxg", dataset])
    snapshots = []
    if snapshot.returncode == 0:
        for line in snapshot.stdout.decode("utf-8", "replace").splitlines():
            name, separator, guid = line.partition("\t")
            if separator and name.startswith(dataset + "@"):
                snapshots.append({"name": name.rsplit("@", 1)[1], "guid": guid})
    token = properties.get("receive_resume_token")
    state = {
        "status": "interrupted" if token and token != "-" else "ready",
        "dataset_guid": properties.get("guid"),
        "available": int(properties["available"]) if properties.get("available", "").isdigit() else None,
        "snapshots": snapshots,
    }
    if token and token != "-":
        state["resume_token"] = token
    return state


def _query_available(dataset: str) -> int | None:
    """Read available space from the nearest existing parent dataset."""
    candidate = dataset
    while "/" in candidate:
        candidate = candidate.rsplit("/", 1)[0]
        result = _run_zfs(["zfs", "get", "-H", "-p", "-o", "value", "available", candidate])
        if result.returncode == 0:
            value = result.stdout.decode("utf-8", "replace").strip()
            return int(value) if value.isdigit() else None
    return None


def _lock_root(config_path: Path) -> Path:
    """Resolve a private receiver lock directory from main configuration."""
    config = _load_json_object(config_path, "main configuration")
    settings = config.get("settings")
    if not isinstance(settings, dict):
        raise ReceiveError("main configuration settings must be an object")
    statfile = settings.get("statfile")
    if not isinstance(statfile, str) or not statfile:
        raise ReceiveError("main configuration requires settings.statfile")
    return Path(statfile).parent / "receive-locks"


def _state_path(config_path: Path) -> Path:
    """Resolve the private receiver state path."""
    return _lock_root(config_path).parent / "downstream-receives.json"


@contextmanager
def _locked_state(config_path: Path, *, write: bool = True) -> Iterator[tuple[Path, dict]]:
    """Lock, load, and atomically persist receiver runtime state."""
    path = _state_path(config_path)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = _load_json_object(path, "receiver state") if path.exists() else {"packages": {}}
            if not isinstance(state.get("packages"), dict):
                raise ReceiveError("receiver state packages must be an object")
            yield path, state
            if not write:
                return
            fd, temporary_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    json.dump(state, output, sort_keys=True)
                os.chmod(temporary_name, 0o600)
                os.replace(temporary_name, path)
            except Exception:
                try:
                    os.unlink(temporary_name)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _record_package_state(config_path: Path, package: UpstreamPackage, values: Mapping[str, object]) -> None:
    """Atomically merge one package's receiver state."""
    with _locked_state(config_path) as (_, state):
        packages = state["packages"]
        current = packages.setdefault(package.package_id, {})
        if not isinstance(current, dict):
            raise ReceiveError("package receiver state must be an object")
        current.update(values)
        current["updated_at"] = time.time()


def _read_package_state(config_path: Path, package_id: str) -> dict:
    """Read a copy of one package's receiver state."""
    with _locked_state(config_path, write=False) as (_, state):
        value = state["packages"].get(package_id, {})
        if not isinstance(value, dict):
            raise ReceiveError("package receiver state must be an object")
        return value.copy()


def _get_zfs_property(dataset: str, property_name: str) -> str:
    """Read one local ZFS property."""
    result = _run_zfs(["zfs", "get", "-H", "-o", "value", property_name, dataset])
    if result.returncode != 0:
        raise ReceiveError(f"cannot read ZFS {property_name} for configured dataset")
    value = result.stdout.decode("utf-8", "replace").strip()
    if not value or value in {"-", "legacy", "none"}:
        raise ReceiveError(f"configured dataset has no usable {property_name}")
    return value


@contextmanager
def acquire_package_lock(config_path: Path, upstream_id: str, package_id: str) -> Iterator[None]:
    """Acquire an exclusive nonblocking lock for one receiving package."""
    root = _lock_root(config_path)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    lock_path = root / f"{package_id}.lock"
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReceiveError("package receiver is busy") from exc
        yield


def receive_zfs(dataset: str, stream: BinaryIO) -> dict:
    """Receive one resumable ZFS stream into a configured dataset."""
    result = _run_zfs(
        [
            "zfs", "receive", "-s", "-u", "-o", "mountpoint=none", "-o", "canmount=off",
            "-o", "setuid=off", "-o", "devices=off", "-o", "exec=off", dataset,
        ],
        stdin=stream,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        if len(detail) > 512:
            detail = detail[:509] + "..."
        raise ReceiveError(f"zfs receive failed with exit code {result.returncode}: {detail}")
    return {"status": "received"}


def _trace_paths(package: UpstreamPackage, upstream_id: str, target_guid: str) -> tuple[Path, Path]:
    """Resolve private upstream and locally completed trace generation paths."""
    if package.trace_dataset is None:
        raise ReceiveError("trace storage is not configured")
    mountpoint = Path(_get_zfs_property(package.trace_dataset, "mountpoint"))
    if not mountpoint.is_absolute() or not mountpoint.is_mount():
        raise ReceiveError("trace dataset is not mounted")
    generation = mountpoint / "mirrorpy" / upstream_id / package.package_id / target_guid
    return generation / "upstream", generation / "local"


def _ensure_private_snapshot_mount(package: UpstreamPackage, upstream_id: str, snapshot: str, guid: str) -> Path:
    """Mount a received snapshot read-only at a locally selected private path."""
    if package.staging_root is None or package.dataset is None:
        raise ReceiveError("private staging is not configured")
    archive = package.staging_root
    archive.mkdir(parents=True, mode=0o700, exist_ok=True)
    if archive.is_symlink():
        raise ReceiveError("staging_root must not be a symlink")
    for component in (upstream_id, package.package_id, guid, "archive"):
        archive = archive / component
        if archive.is_symlink():
            raise ReceiveError("unsafe snapshot staging path")
        archive.mkdir(mode=0o711, exist_ok=True)
    if archive.is_mount():
        mounted = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", "--target", str(archive)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, check=False, env={**os.environ, "LC_ALL": "C"},
        )
        if mounted.returncode != 0 or mounted.stdout.strip() != f"{package.dataset}@{snapshot}":
            raise ReceiveError("private snapshot path contains a different mount")
        return archive
    if archive.is_symlink() or any(archive.iterdir()):
        raise ReceiveError("private snapshot mount path is unsafe or not empty")
    source = f"{package.dataset}@{snapshot}"
    result = subprocess.run(
        ["mount", "-t", "zfs", "-o", "ro,nodev,nosuid,noexec", source, str(archive)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode != 0:
        raise ReceiveError("cannot mount the received snapshot at its private staging path")
    return archive


def receive_trace(package: UpstreamPackage, upstream_id: str, target_guid: str, stream: BinaryIO) -> dict:
    """Receive and verify one trace tree bound to an archive GUID."""
    from mirror.downstream.trace import receive_trace_stream

    upstream_trace, _ = _trace_paths(package, upstream_id, target_guid)
    upstream_trace.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if upstream_trace.parent.is_symlink():
        raise ReceiveError("trace generation parent must not be a symlink")
    manifest = receive_trace_stream(stream, upstream_trace, package.package_id, target_guid)
    return {"status": "trace_received", "files": len(manifest.files)}


def publish_package(config_path: Path, upstream_id: str, package: UpstreamPackage, target_guid: str) -> dict:
    """Build an optional local trace and atomically publish a received generation."""
    from mirror.downstream.trace import TraceIdentity, build_ftpsync_trace, publish_generation

    state = _read_package_state(config_path, package.package_id)
    if state.get("received_guid") != target_guid:
        raise ReceiveError("requested GUID has not been received")
    snapshot = state.get("received_snapshot")
    if not isinstance(snapshot, str) or package.dataset is None or package.publication_root is None:
        raise ReceiveError("received snapshot publication state is incomplete")
    _require_state_binding(state, upstream_id, package)
    archive_path_value = state.get("archive_path")
    archive_path = _ensure_private_snapshot_mount(package, upstream_id, snapshot, target_guid)
    if archive_path_value != str(archive_path):
        _record_package_state(config_path, package, {"archive_path": str(archive_path)})
    trace_path = None
    if package.method == "zfs-ftpsync":
        if package.trace_identity is None:
            raise ReceiveError("trace identity is not configured")
        upstream_trace, local_trace = _trace_paths(package, upstream_id, target_guid)
        identity = TraceIdentity(**package.trace_identity)
        if local_trace.exists():
            trace_path = local_trace
        else:
            build_ftpsync_trace(upstream_trace, local_trace, identity, archive_root=archive_path)
            trace_path = local_trace
    published = publish_generation(package.publication_root, target_guid, archive_path, trace_path)
    _record_package_state(
        config_path,
        package,
        {
            "dataset": package.dataset,
            "published_guid": target_guid,
            "published_generation_root": str(published / "root"),
            "publication_root": str(package.publication_root),
            "status": "published",
        },
    )
    from mirror.downstream.retirement import RetirementError, retire_generations

    with _locked_state(config_path) as (_, data):
        current = data["packages"][package.package_id]
        try:
            retire_generations(config_path, package, upstream_id, current)
        except (OSError, ValueError, RetirementError) as exc:
            # Publication is already durable. A cleanup failure must not replay the receive.
            print(f"Generation cleanup deferred ({type(exc).__name__})", file=sys.stderr)
    return {"status": "published", "snapshot_guid": target_guid}


def published_replica(config_path: Path, package_id: str) -> tuple[str, str, Path] | None:
    """Return the currently published dataset, GUID, and generation root for a relay."""
    package_id = _require_identifier(package_id, "package")
    config = _load_json_object(config_path, "main configuration")
    packages = config.get("packages")
    configured = packages.get(package_id) if isinstance(packages, dict) else None
    if not isinstance(configured, dict) or not bool(configured.get("disabled", False)):
        return None
    state = _read_package_state(config_path, package_id)
    dataset = state.get("dataset")
    guid = state.get("published_guid")
    root = state.get("published_generation_root")
    if not all(isinstance(value, str) and value for value in (dataset, guid, root)):
        return None
    upstreams = _load_json_object(config_path.with_name("upstreams.json"), "upstream configuration")
    matching: list[tuple[str, UpstreamPackage]] = []
    for upstream_id, upstream in upstreams.items():
        if not isinstance(upstream, dict) or not isinstance(upstream.get("packages"), dict):
            continue
        if package_id in upstream["packages"]:
            matching.append((upstream_id, load_upstream_package(config_path, upstream_id, package_id)))
    if len(matching) != 1:
        return None
    upstream_id, package = matching[0]
    if state.get("upstream_id") != upstream_id or package.dataset != dataset or package.publication_root is None:
        return None
    expected_root = package.publication_root / "generations" / guid / "root"
    if Path(root) != expected_root or not expected_root.is_dir():
        return None
    return dataset, guid, expected_root


def _require_method(request: dict, package: UpstreamPackage) -> None:
    """Verify the request method against local authorization."""
    method = request.get("method", "push")
    if method != package.method:
        raise ReceiveError("requested method does not match local authorization")


def _require_no_local_writer(config_path: Path, package_id: str) -> None:
    """Reject ZFS receive when the same configured package can start a local sync."""
    config = _load_json_object(config_path, "main configuration")
    packages = config.get("packages")
    configured = packages.get(package_id) if isinstance(packages, dict) else None
    if isinstance(configured, dict) and not bool(configured.get("disabled", False)):
        raise ReceiveError("ZFS receive package must be absent or disabled in config.json")


def _require_state_binding(state: Mapping[str, object], upstream_id: str, package: UpstreamPackage) -> None:
    """Prevent persisted state from being rebound by a configuration change."""
    if not state:
        return
    if state.get("upstream_id") != upstream_id or state.get("dataset") != package.dataset:
        raise ReceiveError("receiver state belongs to a different upstream or dataset")


def handle_request(upstream_id: str, config_path: Path, request: dict, stream: BinaryIO) -> dict:
    """Execute one authenticated receiver request."""
    op = request["op"]
    if op == "hello":
        return {"protocol": PROTOCOL_NAME, "version": PROTOCOL_VERSION, "capabilities": list(CAPABILITIES)}

    package = load_upstream_package(config_path, upstream_id, request["package"])
    _require_method(request, package)
    if op == "push":
        if package.method != "push":
            raise ReceiveError("push is not authorized for this package")
        socket_path = _resolve_master_socket(None)
        return mirror.socket.master.push_sync(package.package_id, socket_path=socket_path)
    if package.method not in {"zfs", "zfs-ftpsync"} or package.dataset is None:
        raise ReceiveError("ZFS is not authorized for this package")
    _require_no_local_writer(config_path, package.package_id)
    if op == "zfs_state":
        with acquire_package_lock(config_path, upstream_id, package.package_id):
            stored = _read_package_state(config_path, package.package_id)
            _require_state_binding(stored, upstream_id, package)
            result = query_zfs_state(package.dataset)
            snapshots = result.get("snapshots", [])
            if (stored.get("status") in {"interrupted", "receiving"} and snapshots
                    and snapshots[-1]["guid"] == stored.get("target_guid") and not result.get("resume_token")):
                stored.update(received_guid=snapshots[-1]["guid"], received_snapshot=snapshots[-1]["name"], status="received")
                _record_package_state(config_path, package, stored)
        result["publication"] = {
            field: stored[field] for field in ("status", "received_guid", "trace_guid", "published_guid", "transfer_id", "target_guid")
            if field in stored
        }
        result["snapshots"] = result.get("snapshots", [])[-1:]
        return result
    if op == "zfs_receive":
        _require_identifier(request.get("transfer_id"), "transfer_id")
        _require_guid(request.get("target_guid"))
        with acquire_package_lock(config_path, upstream_id, package.package_id):
            current = _read_package_state(config_path, package.package_id)
            _require_state_binding(current, upstream_id, package)
            if current.get("status") in {"receiving", "interrupted"} and (
                current.get("transfer_id") != request["transfer_id"]
                or current.get("target_guid") != request["target_guid"]
            ):
                raise ReceiveError("another transfer is reserved for this package")
            before = query_zfs_state(package.dataset)
            if before.get("resume_token"):
                if current.get("transfer_id") != request["transfer_id"] or current.get("target_guid") != request["target_guid"]:
                    raise ReceiveError("partial receive belongs to another transfer")
            elif before["status"] == "ready":
                snapshots = before.get("snapshots", [])
                if not snapshots or snapshots[-1]["guid"] != request.get("base_guid"):
                    raise ReceiveError("destination base GUID changed")
            elif before["status"] != "not_initialized" or request.get("base_guid") is not None:
                raise ReceiveError("destination is not ready for the requested stream")
            receiving_state = {
                "dataset": package.dataset,
                "upstream_id": upstream_id,
                "status": "receiving",
                "transfer_id": request["transfer_id"],
                "target_guid": request["target_guid"],
            }
            if current.get("target_guid") != request["target_guid"]:
                # A bootstrap catch-up can supersede a verified, never-mounted base.
                base = current.get("received_guid")
                if (base and base == request.get("base_guid") and current.get("status") == "received"
                        and not current.get("archive_path") and not current.get("published_guid")):
                    generations = current.get("generations", {})
                    generations.setdefault(base, {
                        "guid": base, "snapshot": current["received_snapshot"],
                        "published_at": current["updated_at"], "unpublished": True,
                    })
                    receiving_state["generations"] = generations
                receiving_state["archive_path"] = None
                receiving_state["received_guid"] = None
                receiving_state["received_snapshot"] = None
                receiving_state["trace_guid"] = None
            _record_package_state(
                config_path,
                package,
                receiving_state,
            )
            try:
                result = receive_zfs(package.dataset, stream)
            except ReceiveError:
                _record_package_state(config_path, package, {"status": "interrupted"})
                raise
            state = query_zfs_state(package.dataset)
            snapshots = state.get("snapshots", [])
            if not snapshots or snapshots[-1].get("guid") != request["target_guid"]:
                raise ReceiveError("received snapshot GUID does not match the request")
            result["snapshot_guid"] = request["target_guid"]
            result["snapshot"] = snapshots[-1]["name"]
            _record_package_state(
                config_path,
                package,
                {
                    "dataset": package.dataset,
                    "received_guid": request["target_guid"],
                    "received_snapshot": snapshots[-1]["name"],
                    "status": "received",
                    "transfer_id": request["transfer_id"],
                },
            )
            return result
    if op == "trace_receive":
        if package.method != "zfs-ftpsync":
            raise ReceiveError("trace receive is not authorized for this package")
        _require_identifier(request.get("transfer_id"), "transfer_id")
        target_guid = _require_guid(request.get("target_guid"))
        with acquire_package_lock(config_path, upstream_id, package.package_id):
            state = _read_package_state(config_path, package.package_id)
            _require_state_binding(state, upstream_id, package)
            if state.get("received_guid") != target_guid or state.get("transfer_id") != request["transfer_id"]:
                raise ReceiveError("trace does not match the received archive")
            result = receive_trace(package, upstream_id, target_guid, stream)
            _record_package_state(config_path, package, {"trace_guid": target_guid, "status": "trace_received"})
            return result
    if op == "publish":
        target_guid = _require_guid(request.get("target_guid"))
        with acquire_package_lock(config_path, upstream_id, package.package_id):
            state = _read_package_state(config_path, package.package_id)
            _require_state_binding(state, upstream_id, package)
            if state.get("transfer_id") != _require_identifier(request.get("transfer_id"), "transfer_id"):
                raise ReceiveError("publication does not match the received transfer")
            if package.method == "zfs-ftpsync":
                if state.get("trace_guid") != target_guid:
                    raise ReceiveError("matching trace has not been received")
            return publish_package(config_path, upstream_id, package, target_guid)
    raise ReceiveError("unsupported operation")


def _write_response(output: TextIO, response: dict) -> None:
    """Write one bounded JSON protocol response."""
    output.write(json.dumps(response, separators=(",", ":"), sort_keys=True) + "\n")
    output.flush()


def receive(upstream_id: str, config: str, *, stdin: BinaryIO | None = None, stdout: TextIO | None = None) -> int:
    """Run one restricted SSH receiver request."""
    input_stream = stdin or sys.stdin.buffer
    output_stream = stdout or sys.stdout
    try:
        upstream_id = _require_identifier(upstream_id, "upstream")
        request = decode_request(os.environ.get("SSH_ORIGINAL_COMMAND"))
        response = handle_request(upstream_id, Path(config), request, input_stream)
        _write_response(output_stream, {"ok": True, "result": response})
        return 0
    except (OSError, ReceiveError, TypeError, ValueError) as exc:
        _write_response(output_stream, {"ok": False, "error": str(exc) if isinstance(exc, ReceiveError) else "receiver operation failed"})
        return 1
