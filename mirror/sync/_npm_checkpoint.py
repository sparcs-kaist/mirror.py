"""Private file channel between the npm master hook and worker subprocess."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import uuid
from pathlib import Path
from types import TracebackType
from typing import Any

from ._npm_state import Progress


ROOT = Path("/run/mirror-npm")
MAX_MESSAGE_SIZE = 2 * 1024 * 1024
_RUN_ID = re.compile(r"[a-f0-9]{32}")
_RUN_NAME = re.compile(r"([a-f0-9]{32})-([a-f0-9]{32})")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK


def _run_id(value: object) -> str:
    if not isinstance(value, str) or not _RUN_ID.fullmatch(value):
        raise ValueError("npm checkpoint run_id must contain 32 lowercase hexadecimal characters")
    return value


def _encode_payload(value: object) -> bytes:
    if not isinstance(value, dict):
        raise ValueError("npm checkpoint message must be an object")
    try:
        encoded = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    except (RecursionError, TypeError, ValueError) as exc:
        raise ValueError("npm checkpoint message must be JSON serializable") from exc
    if len(encoded) > MAX_MESSAGE_SIZE:
        raise ValueError(f"npm checkpoint message exceeds {MAX_MESSAGE_SIZE} bytes")
    return encoded


def _progress(value: dict) -> dict:
    """Validate the complete private state and detach nested mutable data."""
    return vars(Progress.load(value))


def _validate_directory(path: Path, *, uid: int | None, gid: int | None, mode: int, label: str) -> os.stat_result:
    try:
        result = path.lstat()
    except FileNotFoundError as exc:
        raise OSError(f"npm checkpoint {label} is missing") from exc
    if not stat.S_ISDIR(result.st_mode):
        raise OSError(f"npm checkpoint {label} is not a directory")
    if uid is not None and result.st_uid != uid:
        raise OSError(f"npm checkpoint {label} has an unexpected owner")
    if gid is not None and result.st_gid != gid:
        raise OSError(f"npm checkpoint {label} has an unexpected group")
    if stat.S_IMODE(result.st_mode) != mode:
        raise OSError(f"npm checkpoint {label} has unsafe permissions")
    return result


def _read_json(path: Path, *, uid: int | None, gid: int | None, mode: int, label: str) -> dict[str, Any]:
    try:
        descriptor = os.open(path, _FILE_FLAGS)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise OSError(f"cannot open npm checkpoint {label}") from exc
    try:
        result = os.fstat(descriptor)
        if not stat.S_ISREG(result.st_mode) or result.st_nlink != 1:
            raise OSError(f"npm checkpoint {label} is not a private regular file")
        if uid is not None and result.st_uid != uid:
            raise OSError(f"npm checkpoint {label} has an unexpected owner")
        if gid is not None and result.st_gid != gid:
            raise OSError(f"npm checkpoint {label} has an unexpected group")
        if stat.S_IMODE(result.st_mode) != mode:
            raise OSError(f"npm checkpoint {label} has unsafe permissions")
        if result.st_size > MAX_MESSAGE_SIZE:
            raise ValueError(f"npm checkpoint {label} exceeds {MAX_MESSAGE_SIZE} bytes")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(MAX_MESSAGE_SIZE + 1)
        if len(raw) > MAX_MESSAGE_SIZE:
            raise ValueError(f"npm checkpoint {label} exceeds {MAX_MESSAGE_SIZE} bytes")
        value = json.loads(raw)
    except (RecursionError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"npm checkpoint {label} is not valid JSON") from exc
    finally:
        os.close(descriptor)
    if not isinstance(value, dict):
        raise ValueError(f"npm checkpoint {label} must be an object")
    return value


def _atomic_json(path: Path, value: dict[str, Any], *, uid: int, gid: int, mode: int) -> None:
    encoded = _encode_payload(value)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600)
    try:
        os.fchown(descriptor, uid, gid)
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(descriptor)
        os.replace(temporary, path)
        directory = os.open(path.parent, _DIRECTORY_FLAGS)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except Exception:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(descriptor)


def run_path(pkgid: str, run_id: str) -> Path:
    """Return the confined transient path for one package run."""
    if (not isinstance(pkgid, str) or not pkgid or len(pkgid) > 512
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in pkgid)):
        raise ValueError("npm checkpoint package ID is invalid")
    run_id = _run_id(run_id)
    try:
        encoded = pkgid.encode()
    except UnicodeEncodeError as exc:
        raise ValueError("npm checkpoint package ID is invalid") from exc
    digest = hashlib.sha256(encoded).hexdigest()[:32]
    return ROOT / f"{digest}-{run_id}"


def _confined(path: Path) -> tuple[Path, str]:
    if not isinstance(path, Path) or path.parent != ROOT:
        raise ValueError("npm checkpoint path is outside its transient root")
    match = _RUN_NAME.fullmatch(path.name)
    if match is None:
        raise ValueError("npm checkpoint path has an invalid run name")
    return path, match.group(2)


def _validate_root(master_uid: int) -> None:
    _validate_directory(ROOT, uid=master_uid, gid=None, mode=0o711, label="root")


def existing_runs() -> set[Path]:
    """Snapshot only npm run names in the master's protected root."""
    if not ROOT.exists():
        return set()
    _validate_root(os.geteuid())
    return {entry for entry in ROOT.iterdir() if _RUN_NAME.fullmatch(entry.name)}


def create(pkgid: str, state: dict, uid: int, gid: int) -> Path:
    """Create a protected transient channel and return its run directory."""
    state = _progress(state)
    master_uid = os.geteuid()
    if type(uid) is not int or uid < 0 or type(gid) is not int or gid < 0:
        raise ValueError("npm checkpoint worker identity is invalid")
    try:
        ROOT.mkdir(mode=0o711)
    except FileExistsError:
        pass
    else:
        ROOT.chmod(0o711)
    _validate_root(master_uid)
    path = run_path(pkgid, state["run_id"])
    path.mkdir(mode=0o700)
    try:
        os.chown(path, master_uid, gid)
        path.chmod(0o710)
        request = path / "request"
        request.mkdir(mode=0o700)
        os.chown(request, uid, gid)
        request.chmod(0o700)
        _atomic_json(path / "init.json", state, uid=master_uid, gid=gid, mode=0o640)
    except Exception:
        cleanup(path)
        raise
    return path


def read_pending(path: Path, uid: int, gid: int) -> dict[str, Any] | None:
    """Read and validate one worker-owned persistence request."""
    master_uid = os.geteuid()
    path, path_run_id = _confined(path)
    _validate_root(master_uid)
    _validate_directory(path, uid=master_uid, gid=gid, mode=0o710, label="run directory")
    _validate_directory(path / "request", uid=uid, gid=gid, mode=0o700, label="request directory")
    pending = path / "request" / "pending.json"
    try:
        message = _read_json(pending, uid=uid, gid=gid, mode=0o600, label="pending request")
    except FileNotFoundError:
        return None
    if set(message) != {"run_id", "batch", "state"}:
        raise ValueError("npm checkpoint request has invalid fields")
    state = _progress(message["state"])
    if (message["run_id"] != path_run_id or state["run_id"] != path_run_id
            or type(message["batch"]) is not int or message["batch"] < 1
            or state["batch"] != message["batch"]):
        raise ValueError("npm checkpoint request is invalid")
    return {"run_id": path_run_id, "batch": message["batch"], "state": state}


def acknowledge(path: Path, run_id: str, batch: int, success: bool, gid: int) -> None:
    """Publish the master's persistence result for one request."""
    path, path_run_id = _confined(path)
    run_id = _run_id(run_id)
    if run_id != path_run_id or type(batch) is not int or batch < 1 or type(success) is not bool:
        raise ValueError("npm checkpoint acknowledgement is invalid")
    master_uid = os.geteuid()
    _validate_root(master_uid)
    _validate_directory(path, uid=master_uid, gid=gid, mode=0o710, label="run directory")
    _atomic_json(
        path / "ack.json",
        {"run_id": run_id, "batch": batch, "success": success},
        uid=master_uid,
        gid=gid,
        mode=0o640,
    )


def cleanup(path: Path) -> None:
    """Remove one confined transient channel without following links."""
    path, _ = _confined(path)
    _validate_root(os.geteuid())
    result = path.lstat()
    if not stat.S_ISDIR(result.st_mode) or path.is_symlink() or result.st_uid != os.geteuid():
        raise OSError("refusing unsafe npm checkpoint cleanup")
    request = path / "request"
    if request.exists():
        request_result = request.lstat()
        if not stat.S_ISDIR(request_result.st_mode) or request.is_symlink():
            raise OSError("refusing unsafe npm checkpoint request cleanup")
        for child in request.iterdir():
            child_result = child.lstat()
            if not stat.S_ISREG(child_result.st_mode) or child_result.st_nlink != 1:
                raise OSError("refusing unsafe npm checkpoint file cleanup")
            child.unlink()
        request.rmdir()
    for child in path.iterdir():
        child_result = child.lstat()
        if not stat.S_ISREG(child_result.st_mode) or child_result.st_nlink != 1:
            raise OSError("refusing unsafe npm checkpoint file cleanup")
        child.unlink()
    path.rmdir()


class CheckpointClient:
    """Exchange npm progress with the master through one protected run path."""

    def __init__(self, path: Path) -> None:
        self.path, self._path_run_id = _confined(path)
        self.state: dict[str, Any] | None = None
        self._batch = 0
        self._master_uid: int | None = None

    def __enter__(self) -> "CheckpointClient":
        if self.state is not None:
            raise RuntimeError("npm checkpoint client is already open")
        root = _validate_directory(ROOT, uid=None, gid=None, mode=0o711, label="root")
        master_uid = root.st_uid
        _validate_directory(
            self.path, uid=master_uid, gid=os.getegid(), mode=0o710, label="run directory",
        )
        _validate_directory(
            self.path / "request", uid=os.geteuid(), gid=os.getegid(),
            mode=0o700, label="request directory",
        )
        initial = _read_json(
            self.path / "init.json", uid=master_uid, gid=os.getegid(),
            mode=0o640, label="initial state",
        )
        self.state = _progress(initial)
        if self.state["run_id"] != self._path_run_id:
            raise ValueError("npm checkpoint initial state does not match its run path")
        self._batch = self.state["batch"]
        self._master_uid = master_uid
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        self.state = None
        self._master_uid = None

    def save(self, state: dict) -> None:
        """Block until the master durably accepts the next complete state."""
        if self.state is None or self._master_uid is None:
            raise OSError("npm checkpoint client is not open")
        next_batch = self._batch + 1
        if state.get("run_id") != self._path_run_id:
            raise ValueError("npm checkpoint state belongs to a different run")
        normalized = _progress(dict(state, batch=next_batch))
        request = self.path / "request" / "pending.json"
        if request.exists():
            raise OSError("npm checkpoint request is already pending")
        _atomic_json(
            request,
            {"run_id": self._path_run_id, "batch": next_batch, "state": normalized},
            uid=os.geteuid(),
            gid=os.getegid(),
            mode=0o600,
        )
        while True:
            if not self.path.exists():
                raise OSError("npm checkpoint channel disappeared")
            try:
                response = _read_json(
                    self.path / "ack.json",
                    uid=self._master_uid,
                    gid=os.getegid(),
                    mode=0o640,
                    label="acknowledgement",
                )
            except FileNotFoundError:
                time.sleep(0.05)
                continue
            if set(response) != {"run_id", "batch", "success"} or response["run_id"] != self._path_run_id:
                raise ValueError("npm checkpoint acknowledgement is invalid")
            batch = response["batch"]
            if type(batch) is not int or batch < 1 or type(response["success"]) is not bool:
                raise ValueError("npm checkpoint acknowledgement is invalid")
            if batch < next_batch:
                time.sleep(0.05)
                continue
            if batch > next_batch:
                raise ValueError("npm checkpoint acknowledgement is ahead of the request")
            if response["success"] is not True:
                raise OSError("npm checkpoint persistence was rejected")
            try:
                request.unlink()
            except FileNotFoundError as exc:
                raise OSError("npm checkpoint request disappeared before acknowledgement") from exc
            self._batch = next_batch
            self.state = normalized
            return


__all__ = [
    "ROOT",
    "MAX_MESSAGE_SIZE",
    "CheckpointClient",
    "acknowledge",
    "cleanup",
    "create",
    "existing_runs",
    "read_pending",
    "run_path",
]
