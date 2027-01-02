"""Transfer, generate, and publish repository trace metadata."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import struct
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO


STREAM_MAGIC = b"MIRROR-TRACE\x00\x01"
_HEADER = struct.Struct("!14sQ")


@dataclass(frozen=True)
class TraceLimits:
    """Limits applied before and during trace transfer."""

    max_files: int = 10_000
    max_file_size: int = 16 * 1024 * 1024
    max_total_size: int = 64 * 1024 * 1024
    max_manifest_size: int = 4 * 1024 * 1024

    def __post_init__(self) -> None:
        if min(self.max_files, self.max_file_size, self.max_total_size, self.max_manifest_size) <= 0:
            raise ValueError("trace limits must be positive")


@dataclass(frozen=True)
class TraceFile:
    """One regular file in a trace stream."""

    path: str
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class TraceManifest:
    """Manifest binding a trace tree to one package generation."""

    package_id: str
    snapshot_guid: str
    files: tuple[TraceFile, ...]
    version: int = 1


@dataclass(frozen=True)
class TraceIdentity:
    """Local identity written into an ftpsync-compatible trace."""

    mirror_name: str
    hostname: str
    upstream: str
    maintainer: str = ""
    sponsor: str = ""
    country: str = ""
    location: str = ""
    throughput: str = ""
    architecture_configuration: str = "ALL"

    def __post_init__(self) -> None:
        for name, value in self.__dict__.items():
            if not isinstance(value, str):
                raise ValueError(f"{name} must be a string")
            if "\n" in value or "\r" in value:
                raise ValueError(f"{name} must be a single line")
        if not self.mirror_name or not self.hostname or not self.upstream:
            raise ValueError("mirror_name, hostname, and upstream are required")
        if PurePosixPath(self.mirror_name).name != self.mirror_name or self.mirror_name.startswith("_"):
            raise ValueError("mirror_name must be a safe trace filename")


def _validate_identifier(value: str, name: str) -> str:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 255:
        raise ValueError(f"invalid {name}")
    if any(char in value for char in "\x00\r\n"):
        raise ValueError(f"invalid {name}")
    return value


def _validate_relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or value != path.as_posix():
        raise ValueError(f"unsafe trace path: {value!r}")
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"unsafe trace path: {value!r}")
    if len(value.encode("utf-8")) > 4096:
        raise ValueError("trace path is too long")
    return path


def _iter_source_files(source_dir: Path) -> list[Path]:
    if not source_dir.is_dir() or source_dir.is_symlink():
        raise ValueError(f"trace source is not a directory: {source_dir}")
    files: list[Path] = []
    for root, dirnames, filenames in os.walk(source_dir, followlinks=False):
        root_path = Path(root)
        for dirname in dirnames:
            path = root_path / dirname
            if path.is_symlink():
                raise ValueError(f"trace source contains a symlink: {path}")
        for filename in filenames:
            path = root_path / filename
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise ValueError(f"trace source contains a non-regular file: {path}")
            files.append(path)
    return sorted(files, key=lambda path: path.relative_to(source_dir).as_posix())


def _hash_file(path: Path, max_size: int) -> tuple[int, int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > max_size:
                raise ValueError(f"trace file exceeds size limit: {path}")
            digest.update(chunk)
    info = path.stat()
    if info.st_size != size:
        raise RuntimeError(f"trace file changed while hashing: {path}")
    return size, info.st_mtime_ns, digest.hexdigest()


def build_trace_manifest(source_dir: Path | str, package_id: str, snapshot_guid: str, limits: TraceLimits = TraceLimits()) -> TraceManifest:
    """Build and validate a manifest for a trace directory."""
    source = Path(source_dir)
    package = _validate_identifier(package_id, "package ID")
    guid = _validate_identifier(str(snapshot_guid), "snapshot GUID")
    paths = _iter_source_files(source)
    if len(paths) > limits.max_files:
        raise ValueError("trace contains too many files")
    total = 0
    entries: list[TraceFile] = []
    for path in paths:
        relative = path.relative_to(source).as_posix()
        _validate_relative_path(relative)
        size, mtime_ns, digest = _hash_file(path, limits.max_file_size)
        total += size
        if total > limits.max_total_size:
            raise ValueError("trace exceeds total size limit")
        entries.append(TraceFile(relative, size, mtime_ns, digest))
    return TraceManifest(package, guid, tuple(entries))


def _manifest_bytes(manifest: TraceManifest, limits: TraceLimits) -> bytes:
    payload = {
        "version": manifest.version,
        "package_id": manifest.package_id,
        "snapshot_guid": manifest.snapshot_guid,
        "files": [entry.__dict__ for entry in manifest.files],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > limits.max_manifest_size:
        raise ValueError("trace manifest exceeds size limit")
    return encoded


def write_trace_stream(source_dir: Path | str, output: BinaryIO, package_id: str, snapshot_guid: str, limits: TraceLimits = TraceLimits()) -> TraceManifest:
    """Write a bounded trace stream and return its manifest."""
    source = Path(source_dir)
    manifest = build_trace_manifest(source, package_id, snapshot_guid, limits)
    encoded = _manifest_bytes(manifest, limits)
    output.write(_HEADER.pack(STREAM_MAGIC, len(encoded)))
    output.write(encoded)
    for entry in manifest.files:
        path = source.joinpath(*PurePosixPath(entry.path).parts)
        digest = hashlib.sha256()
        written = 0
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                written += len(chunk)
                if written > entry.size:
                    raise RuntimeError(f"trace file changed while streaming: {entry.path}")
                digest.update(chunk)
                output.write(chunk)
        if written != entry.size or digest.hexdigest() != entry.sha256:
            raise RuntimeError(f"trace file changed while streaming: {entry.path}")
    return manifest


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise ValueError("truncated trace stream")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _parse_manifest(encoded: bytes, limits: TraceLimits) -> TraceManifest:
    try:
        payload = json.loads(encoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid trace manifest") from exc
    if not isinstance(payload, dict) or set(payload) != {"version", "package_id", "snapshot_guid", "files"}:
        raise ValueError("invalid trace manifest fields")
    if payload["version"] != 1 or not isinstance(payload["files"], list):
        raise ValueError("unsupported trace manifest")
    if len(payload["files"]) > limits.max_files:
        raise ValueError("trace contains too many files")
    package_id = _validate_identifier(payload["package_id"], "package ID")
    snapshot_guid = _validate_identifier(payload["snapshot_guid"], "snapshot GUID")
    files: list[TraceFile] = []
    total = 0
    previous = ""
    for raw in payload["files"]:
        if not isinstance(raw, dict) or set(raw) != {"path", "size", "mtime_ns", "sha256"}:
            raise ValueError("invalid trace file entry")
        path = _validate_relative_path(raw["path"]).as_posix()
        if path <= previous:
            raise ValueError("trace paths must be unique and sorted")
        previous = path
        size = raw["size"]
        mtime_ns = raw["mtime_ns"]
        digest = raw["sha256"]
        if not isinstance(size, int) or size < 0 or size > limits.max_file_size:
            raise ValueError("invalid trace file size")
        if not isinstance(mtime_ns, int) or mtime_ns < 0:
            raise ValueError("invalid trace modification time")
        if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("invalid trace file digest")
        total += size
        if total > limits.max_total_size:
            raise ValueError("trace exceeds total size limit")
        files.append(TraceFile(path, size, mtime_ns, digest))
    return TraceManifest(package_id, snapshot_guid, tuple(files))


def receive_trace_stream(input_stream: BinaryIO, target_dir: Path | str, expected_package_id: str, expected_snapshot_guid: str, limits: TraceLimits = TraceLimits()) -> TraceManifest:
    """Receive a verified trace tree into a new directory."""
    header = _read_exact(input_stream, _HEADER.size)
    magic, manifest_size = _HEADER.unpack(header)
    if magic != STREAM_MAGIC or manifest_size > limits.max_manifest_size:
        raise ValueError("invalid trace stream header")
    manifest = _parse_manifest(_read_exact(input_stream, manifest_size), limits)
    if manifest.package_id != expected_package_id or manifest.snapshot_guid != str(expected_snapshot_guid):
        raise ValueError("trace stream does not match the reserved generation")
    target = Path(target_dir)
    created = False
    try:
        target.mkdir(mode=0o700, parents=False, exist_ok=False)
        created = True
        for entry in manifest.files:
            destination = target.joinpath(*PurePosixPath(entry.path).parts)
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            digest = hashlib.sha256()
            remaining = entry.size
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(destination, flags, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                while remaining:
                    chunk = _read_exact(input_stream, min(remaining, 1024 * 1024))
                    stream.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
            if digest.hexdigest() != entry.sha256:
                raise ValueError(f"trace digest mismatch: {entry.path}")
            os.utime(destination, ns=(entry.mtime_ns, entry.mtime_ns), follow_symlinks=False)
        if input_stream.read(1):
            raise ValueError("trace stream has trailing data")
        return manifest
    except Exception:
        if created:
            shutil.rmtree(target, ignore_errors=True)
        raise


def _copy_trace_tree(source: Path, target: Path) -> None:
    manifest = build_trace_manifest(source, "local", "local")
    target.mkdir(mode=0o700, parents=False, exist_ok=False)
    for entry in manifest.files:
        source_path = source.joinpath(*PurePosixPath(entry.path).parts)
        target_path = target.joinpath(*PurePosixPath(entry.path).parts)
        target_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(source_path, target_path, follow_symlinks=False)
        os.utime(target_path, ns=(entry.mtime_ns, entry.mtime_ns), follow_symlinks=False)


def _read_archive_serial(master_trace: Path) -> str | None:
    if not master_trace.is_file() or master_trace.is_symlink():
        return None
    with master_trace.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if line.startswith("Archive serial:"):
                value = line.partition(":")[2].strip()
                return value or None
    return None


def _discover_architectures(archive_root: Path | None) -> str | None:
    if archive_root is None:
        return None
    dists = archive_root / "dists"
    if not dists.is_dir() or dists.is_symlink():
        return None
    architectures: set[str] = set()
    for path in dists.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.name.startswith("Packages.") and path.parent.name.startswith("binary-"):
            architectures.add(path.parent.name.removeprefix("binary-"))
        elif path.name.startswith("Sources.") and path.parent.name == "source":
            architectures.add("source")
    return " ".join(sorted(architectures)) or None


def _atomic_write(path: Path, content: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _build_ftpsync_trace(upstream_trace_dir: Path | str, target_dir: Path | str, identity: TraceIdentity, archive_root: Path | str | None = None, now: datetime | None = None) -> Path:
    source = Path(upstream_trace_dir)
    target = Path(target_dir)
    archive = Path(archive_root) if archive_root is not None else None
    _copy_trace_tree(source, target)
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        raise ValueError("trace time must include a timezone")
    current_time = current_time.astimezone(timezone.utc)
    # Match the leading POSIX date line consumed by ftpsync readers.
    stamp, year = current_time.ctime().rsplit(" ", 1)
    fields = [
        f"{stamp} UTC {year}",
        f"Date: {format_datetime(current_time)}",
        f"Date-Started: {format_datetime(current_time)}",
    ]
    serial = _read_archive_serial(target / "master")
    if serial:
        fields.append(f"Archive serial: {serial}")
    fields.extend([
        "Creator: mirror.py zfs-ftpsync",
        f"Running on host: {identity.hostname}",
    ])
    optional = (
        ("Maintainer", identity.maintainer),
        ("Sponsor", identity.sponsor),
        ("Country", identity.country),
        ("Location", identity.location),
        ("Throughput", identity.throughput),
    )
    fields.extend(f"{name}: {value}" for name, value in optional if value)
    fields.append("Trigger: mirror.py zfs-ftpsync")
    architectures = _discover_architectures(archive)
    if architectures:
        fields.append(f"Architectures: {architectures}")
    fields.extend([
        f"Architectures-Configuration: {identity.architecture_configuration}",
        f"Upstream-mirror: {identity.upstream}",
        "Transfer-Method: ZFS",
    ])
    local_trace = target / identity.mirror_name
    _atomic_write(local_trace, "\n".join(fields) + "\n")

    upstream_hierarchy = target / "_hierarchy.mirror"
    hierarchy_lines: list[str] = []
    if upstream_hierarchy.is_file() and not upstream_hierarchy.is_symlink():
        hierarchy_lines = upstream_hierarchy.read_text(encoding="utf-8", errors="replace").splitlines()
    local_row = f"{identity.mirror_name} {identity.mirror_name} {identity.hostname} {identity.upstream}"
    hierarchy_lines = [line for line in hierarchy_lines if not line.startswith(f"{identity.mirror_name} ")]
    hierarchy_lines.append(local_row)
    hierarchy = "\n".join(hierarchy_lines) + "\n"
    _atomic_write(target / "_hierarchy", hierarchy)
    _atomic_write(target / "_hierarchy.mirror", hierarchy)

    trace_files = [path for path in target.iterdir() if path.is_file() and not path.is_symlink() and not path.name.startswith("_")]
    trace_files.sort(key=lambda path: (path.stat().st_mtime_ns, path.name))
    _atomic_write(target / "_traces", "\n".join(path.name for path in trace_files) + "\n")
    return local_trace


def build_ftpsync_trace(upstream_trace_dir: Path | str, target_dir: Path | str, identity: TraceIdentity, archive_root: Path | str | None = None, now: datetime | None = None) -> Path:
    """Create a new local trace generation from an upstream trace tree."""
    target = Path(target_dir)
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    try:
        return _build_ftpsync_trace(upstream_trace_dir, target, identity, archive_root, now)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _make_tree_read_only(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"publication tree is a symlink: {path}")
    for root, dirnames, filenames in os.walk(path, followlinks=False):
        root_path = Path(root)
        os.chmod(root_path, 0o555)
        for name in dirnames:
            child = root_path / name
            if child.is_symlink():
                raise ValueError(f"publication tree contains a symlink: {child}")
        for name in filenames:
            child = root_path / name
            if child.is_symlink() or not child.is_file():
                raise ValueError(f"publication tree contains an unsafe file: {child}")
            os.chmod(child, 0o444)


def _validate_archive_tree(archive: Path) -> None:
    """Reject archive entries that could escape a published snapshot."""
    root = archive.resolve(strict=True)
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                        continue
                    if stat.S_ISREG(info.st_mode):
                        continue
                    if not stat.S_ISLNK(info.st_mode):
                        raise ValueError(f"archive contains an unsafe special file: {path}")
                    target = Path(os.readlink(path))
                    candidate = target if target.is_absolute() else path.parent / target
                    lexical_target = Path(os.path.abspath(candidate))
                    if not lexical_target.is_relative_to(root):
                        raise ValueError(f"archive symlink escapes the snapshot: {path}")
                    try:
                        resolved = candidate.resolve(strict=False)
                    except (OSError, RuntimeError) as exc:
                        raise ValueError(f"archive contains an invalid symlink: {path}") from exc
                    if not resolved.is_relative_to(root):
                        raise ValueError(f"archive symlink escapes the snapshot: {path}")
        except FileNotFoundError as exc:
            raise ValueError("archive changed during publication validation") from exc


def _compose_publication_root(descriptor: Path, archive: Path, trace: Path | None) -> None:
    root = descriptor / "root"
    if trace is None:
        os.symlink(archive, root, target_is_directory=True)
        return
    archive_project = archive / "project"
    embedded_trace = archive_project / "trace"
    if not archive_project.is_dir() or archive_project.is_symlink():
        raise ValueError("archive project path must be a real directory")
    if not embedded_trace.is_dir() or embedded_trace.is_symlink():
        raise ValueError("archive project/trace path must be a real directory")
    root.mkdir(mode=0o700)
    for child in archive.iterdir():
        if child.name != "project":
            os.symlink(child, root / child.name, target_is_directory=child.is_dir())
    project = root / "project"
    project.mkdir(mode=0o700)
    for child in archive_project.iterdir():
        if child.name != "trace":
            os.symlink(child, project / child.name, target_is_directory=child.is_dir())
    os.symlink(trace, project / "trace", target_is_directory=True)
    os.chmod(project, 0o555)
    os.chmod(root, 0o555)


def publish_generation(publication_root: Path | str, generation: str, archive_path: Path | str, trace_path: Path | str | None = None) -> Path:
    """Atomically point ``current`` at one immutable publication descriptor."""
    generation_id = _validate_identifier(generation, "generation")
    if "/" in generation_id:
        raise ValueError("invalid generation")
    root = Path(publication_root)
    archive_input = Path(archive_path)
    if archive_input.is_symlink():
        raise ValueError("archive path must not be a symlink")
    archive = archive_input.resolve(strict=True)
    if not archive.is_dir():
        raise ValueError("archive path is not a directory")
    _validate_archive_tree(archive)
    trace = Path(trace_path).resolve(strict=True) if trace_path is not None else None
    if trace is not None:
        if not trace.is_dir():
            raise ValueError("trace path is not a directory")
        _make_tree_read_only(trace)
    generations = root / "generations"
    generations.mkdir(mode=0o755, parents=True, exist_ok=True)
    descriptor = generations / generation_id
    manifest = {"version": 1, "generation": generation_id, "archive": str(archive), "trace": str(trace) if trace else None}
    if descriptor.exists():
        existing = json.loads((descriptor / "publication.json").read_text(encoding="utf-8"))
        if existing != manifest:
            raise ValueError("generation already exists with different paths")
    else:
        descriptor.mkdir(mode=0o700, exist_ok=False)
        try:
            os.symlink(archive, descriptor / "archive", target_is_directory=True)
            if trace is not None:
                os.symlink(trace, descriptor / "trace", target_is_directory=True)
            _compose_publication_root(descriptor, archive, trace)
            _atomic_write(descriptor / "publication.json", json.dumps(manifest, sort_keys=True) + "\n")
            os.chmod(descriptor / "publication.json", 0o444)
            os.chmod(descriptor, 0o555)
        except Exception:
            shutil.rmtree(descriptor, ignore_errors=True)
            raise
    temporary = root / f".current.{os.getpid()}"
    try:
        temporary.unlink(missing_ok=True)
        os.symlink(Path("generations") / generation_id, temporary, target_is_directory=True)
        os.replace(temporary, root / "current")
    finally:
        temporary.unlink(missing_ok=True)
    return descriptor


def get_published_generation(publication_root: Path | str) -> dict | None:
    """Return the current publication descriptor, if present."""
    manifest = Path(publication_root) / "current" / "publication.json"
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(payload, dict) or set(payload) != {"version", "generation", "archive", "trace"} or payload["version"] != 1:
        raise ValueError("invalid publication descriptor")
    return payload


def _send_command(args: argparse.Namespace) -> int:
    write_trace_stream(args.source, sys.stdout.buffer, args.package, args.snapshot_guid)
    return 0


def _receive_command(args: argparse.Namespace) -> int:
    receive_trace_stream(sys.stdin.buffer, args.target, args.package, args.snapshot_guid)
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    send = subparsers.add_parser("send")
    send.add_argument("--source", type=Path, required=True)
    send.add_argument("--package", required=True)
    send.add_argument("--snapshot-guid", required=True)
    send.set_defaults(handler=_send_command)
    receive = subparsers.add_parser("receive")
    receive.add_argument("--target", type=Path, required=True)
    receive.add_argument("--package", required=True)
    receive.add_argument("--snapshot-guid", required=True)
    receive.set_defaults(handler=_receive_command)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the trace stream helper."""
    args = _parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
