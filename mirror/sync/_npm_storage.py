import contextlib
import errno
import fcntl
import json
import os
import re
import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO


_MAX_INDEX_SIZE = 128 * 1024 * 1024
_SIZE_XATTR = "user.mirror.size"
_MARKER_NAME = "owner.json"
_LOCK_NAME = "lock"
_STAGING_NAME = "staging"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_XATTR_MISSING = {errno.ENODATA, getattr(errno, "ENOATTR", errno.ENODATA)}
_XATTR_UNSUPPORTED = {
    errno.ENOTSUP,
    getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
    getattr(errno, "ENOSYS", errno.ENOTSUP),
    errno.EPERM,
}


class StorageError(RuntimeError):
    """Raised when an npm storage path or ownership check is unsafe."""


def _validate_component(component: str) -> str:
    if not isinstance(component, str) or not component or component in {".", ".."}:
        raise ValueError("npm storage path contains an invalid component")
    if "\\" in component or "/" in component or "\x00" in component:
        raise ValueError("npm storage path component contains a path separator")
    if any(ord(character) < 32 or ord(character) == 127 for character in component):
        raise ValueError("npm storage path component contains a control character")
    return component


def _package_parts(name: str) -> tuple[str, ...]:
    if not isinstance(name, str) or not name or name.startswith("/") or name.endswith("/"):
        raise ValueError("npm package name must be a non-empty relative name")
    parts = tuple(name.split("/"))
    if name.startswith("@"):
        if len(parts) != 2 or parts[0] == "@":
            raise ValueError("scoped npm package names must contain a scope and package")
    elif len(parts) != 1:
        raise ValueError("unscoped npm package names cannot contain a slash")
    return tuple(_validate_component(part) for part in parts)


def _managed_path(path: str) -> tuple[tuple[str, ...], str]:
    if not isinstance(path, str) or not path or path.startswith("/") or path.endswith("/"):
        raise ValueError("npm storage path must be a non-empty relative POSIX path")
    parts = tuple(path.split("/"))
    for part in parts:
        _validate_component(part)
    scoped = parts[0].startswith("@")
    package_length = 2 if scoped else 1
    if scoped and (len(parts) < 2 or parts[0] == "@"):
        raise ValueError("npm storage path has an invalid scoped package")
    suffix = parts[package_length:]
    if suffix == ("index.json",):
        return parts, "index"
    if len(suffix) == 2 and suffix[0] == "-" and suffix[1].endswith(".tgz"):
        return parts, "tarball"
    raise ValueError("npm storage path is not a managed index or tarball")


def _validate_absolute_directory(path: Path) -> tuple[str, ...]:
    if not isinstance(path, Path):
        raise TypeError("npm destination must be a pathlib.Path")
    if not path.is_absolute() or path == Path("/"):
        raise ValueError("npm destination must be an absolute non-root path")
    parts = path.parts[1:]
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("npm destination must not contain traversal components")
    for part in parts:
        _validate_component(part)
    return parts


def _open_absolute_directory(path: Path, *, create_leaf: bool, create_mode: int = 0o755) -> int:
    parts = _validate_absolute_directory(path)
    directory_fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        for index, part in enumerate(parts):
            is_leaf = index == len(parts) - 1
            try:
                next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory_fd)
            except FileNotFoundError:
                if not create_leaf or not is_leaf:
                    raise
                os.mkdir(part, mode=create_mode, dir_fd=directory_fd)
                next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        return directory_fd
    except Exception:
        os.close(directory_fd)
        raise


def _regular_file_stat(directory_fd: int, name: str) -> os.stat_result | None:
    try:
        result = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(result.st_mode):
        raise StorageError(f"refusing non-regular npm storage file: {name}")
    if result.st_nlink != 1:
        raise StorageError(f"refusing hard-linked npm storage file: {name}")
    return result


def _write_synced(descriptor: int, payload: bytes) -> None:
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


class Store:
    """Manage one dedicated npm mirror destination safely.

    Args:
        dst: Absolute directory containing public package files.

    Returns:
        A context manager that holds an exclusive destination lock.
    """

    def __init__(self, dst: Path) -> None:
        _validate_absolute_directory(dst)
        self.dst = dst
        self.private = dst.parent / f".{dst.name}-private"
        self._dst_fd: int | None = None
        self._private_fd: int | None = None
        self._staging_fd: int | None = None
        self._lock_fd: int | None = None
        self._identity: tuple[int, int] | None = None
        self._private_identity: tuple[int, int] | None = None
        self._mutation_lock = threading.RLock()

    def __enter__(self) -> "Store":
        if self._dst_fd is not None:
            raise RuntimeError("npm store is already open")
        self._dst_fd = _open_absolute_directory(self.dst, create_leaf=True)
        try:
            self._private_fd = _open_absolute_directory(
                self.private,
                create_leaf=True,
                create_mode=0o700,
            )
            private_stat = os.fstat(self._private_fd)
            if private_stat.st_uid != os.geteuid():
                raise StorageError("npm private directory is owned by another user")
            if stat.S_IMODE(private_stat.st_mode) & 0o077:
                raise StorageError("npm private directory permissions must exclude group and other users")
            self._private_identity = (private_stat.st_dev, private_stat.st_ino)
            destination_stat = os.fstat(self._dst_fd)
            if destination_stat.st_dev != private_stat.st_dev:
                raise StorageError("npm destination and private staging must share a filesystem")
            self._identity = (destination_stat.st_dev, destination_stat.st_ino)
            self._lock_fd = os.open(
                _LOCK_NAME,
                os.O_RDWR
                | os.O_CREAT
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                0o600,
                dir_fd=self._private_fd,
            )
            lock_stat = os.fstat(self._lock_fd)
            if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_nlink != 1:
                raise StorageError("npm private lock is not a private regular file")
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._initialize_or_verify_marker()
            self._staging_fd = self._open_private_staging()
            self._clean_staging()
            return self
        except Exception:
            self.close()
            raise

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        """Close all directory descriptors and release the destination lock."""
        for attribute in ("_staging_fd", "_lock_fd", "_private_fd", "_dst_fd"):
            descriptor = getattr(self, attribute)
            if descriptor is not None:
                if attribute == "_lock_fd":
                    with contextlib.suppress(OSError):
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(descriptor)
                setattr(self, attribute, None)
        self._identity = None
        self._private_identity = None

    def _require_open(self) -> tuple[int, int, int]:
        if self._dst_fd is None or self._private_fd is None or self._staging_fd is None:
            raise RuntimeError("npm store is not open")
        return self._dst_fd, self._private_fd, self._staging_fd

    def _initialize_or_verify_marker(self) -> None:
        assert self._dst_fd is not None
        assert self._private_fd is not None
        marker = self._read_marker()
        if marker is None:
            if os.listdir(self._dst_fd):
                raise StorageError("npm destination must be empty before first use")
            unexpected = set(os.listdir(self._private_fd)) - {_LOCK_NAME}
            if unexpected:
                raise StorageError("npm private directory contains unowned files")
            self._write_marker()
        else:
            self._validate_marker(marker)

    def _read_marker(self) -> dict[str, Any] | None:
        assert self._private_fd is not None
        marker_stat = _regular_file_stat(self._private_fd, _MARKER_NAME)
        if marker_stat is None:
            return None
        if marker_stat.st_size > 4096:
            raise StorageError("npm ownership marker is too large")
        descriptor = os.open(_MARKER_NAME, _FILE_FLAGS, dir_fd=self._private_fd)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise StorageError("npm ownership marker is unsafe")
            payload = bytearray()
            while len(payload) <= 4096:
                chunk = os.read(descriptor, 4097 - len(payload))
                if not chunk:
                    break
                payload.extend(chunk)
        finally:
            os.close(descriptor)
        if len(payload) > 4096:
            raise StorageError("npm ownership marker is too large")
        try:
            value = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise StorageError("npm ownership marker is invalid") from error
        if not isinstance(value, dict):
            raise StorageError("npm ownership marker must be an object")
        return value

    def _validate_marker(self, marker: dict[str, Any]) -> None:
        if self._identity is None:
            raise RuntimeError("npm destination identity is unavailable")
        expected = {
            "version": 1,
            "destination": str(self.dst),
            "device": self._identity[0],
            "inode": self._identity[1],
        }
        if marker != expected:
            raise StorageError("npm ownership marker does not match the destination")

    def _write_marker(self) -> None:
        assert self._private_fd is not None
        assert self._identity is not None
        payload = json.dumps(
            {
                "version": 1,
                "destination": str(self.dst),
                "device": self._identity[0],
                "inode": self._identity[1],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        temporary = f".{_MARKER_NAME}.{os.getpid()}.{time.time_ns()}.tmp"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=self._private_fd,
        )
        try:
            _write_synced(descriptor, payload)
            os.replace(temporary, _MARKER_NAME, src_dir_fd=self._private_fd, dst_dir_fd=self._private_fd)
            os.fsync(self._private_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=self._private_fd)

    def _open_private_staging(self) -> int:
        assert self._private_fd is not None
        try:
            os.mkdir(_STAGING_NAME, mode=0o700, dir_fd=self._private_fd)
        except FileExistsError:
            pass
        descriptor = os.open(_STAGING_NAME, _DIRECTORY_FLAGS, dir_fd=self._private_fd)
        staging_stat = os.fstat(descriptor)
        if staging_stat.st_uid != os.geteuid():
            os.close(descriptor)
            raise StorageError("npm staging directory is owned by another user")
        if stat.S_IMODE(staging_stat.st_mode) & 0o077:
            os.close(descriptor)
            raise StorageError("npm staging directory permissions must exclude group and other users")
        return descriptor

    def _clean_staging(self) -> None:
        assert self._staging_fd is not None
        for entry in os.scandir(self._staging_fd):
            result = entry.stat(follow_symlinks=False)
            recovery = re.fullmatch(r"replace\.(\d+)\.\d+\.tmp", entry.name)
            if recovery and stat.S_ISDIR(result.st_mode):
                self._finish_replacements(entry.name, int(recovery[1]))
                continue
            expected_name = re.fullmatch(r"(?:index|tarball\.\d+)\.\d+\.\d+\.tmp", entry.name)
            if not expected_name or not stat.S_ISREG(result.st_mode) or result.st_nlink != 1:
                raise StorageError(f"npm staging contains an unsafe entry: {entry.name}")
            os.unlink(entry.name, dir_fd=self._staging_fd)
        os.fsync(self._staging_fd)

    @contextlib.contextmanager
    def replacements(self, name: str) -> Iterator[int]:
        """Retain the previous contents of paths whose registry digest changed.

        Args:
            name: Package whose index is about to be replaced.

        Yields:
            Private directory descriptor for use by stage(). The index inode
            determines whether to restore the archives after an interruption.
        """
        _, _, staging = self._require_open()
        index, info = self._open_managed(f"{name}/index.json")
        os.close(index)
        directory = f"replace.{info.st_ino}.{time.time_ns()}.tmp"
        os.mkdir(directory, mode=0o700, dir_fd=staging)
        backup = os.open(directory, _DIRECTORY_FLAGS, dir_fd=staging)
        try:
            payload = name.encode("ascii")
            marker = os.open("package", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=backup)
            _write_synced(marker, payload)
            os.fsync(backup)
            os.fsync(staging)
            yield backup
        finally:
            os.close(backup)
            self._finish_replacements(directory, info.st_ino)

    def _finish_replacements(self, directory: str, previous_index: int) -> None:
        _, _, staging = self._require_open()
        backup = os.open(directory, _DIRECTORY_FLAGS, dir_fd=staging)
        try:
            metadata = os.fstat(backup)
            if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
                raise StorageError("unsafe npm replacement directory")
            files = set(os.listdir(backup)) - {"package"}
            marker = _regular_file_stat(backup, "package")
            if files:
                if marker is None or marker.st_size > 512:
                    raise StorageError("missing or invalid npm replacement marker")
                with os.fdopen(os.open("package", _FILE_FLAGS, dir_fd=backup), "rb") as stream:
                    name = stream.read(513).decode("ascii")
                self._restore_archives(backup, name, previous_index, files)
            if marker:
                os.unlink("package", dir_fd=backup)
            os.fsync(backup)
        finally:
            os.close(backup)
        os.rmdir(directory, dir_fd=staging)
        os.fsync(staging)

    def _restore_archives(self, backup: int, name: str, previous_index: int, files: set[str]) -> None:
        with self._mutation_lock:
            self._verify_destination()
            parts = _package_parts(name)
            index, info = self._open_managed(f"{name}/index.json")
            os.close(index)
            archives = self._open_directory((*parts, "-"), create=False)
            try:
                for filename in files:
                    _managed_path(f"{name}/-/{filename}")
                    saved = os.stat(filename, dir_fd=backup, follow_symlinks=False)
                    if not stat.S_ISREG(saved.st_mode):
                        raise StorageError("unsafe npm replacement backup")
                    if saved.st_nlink == 2:
                        # The worker stopped between linking and replacing.
                        live = os.stat(filename, dir_fd=archives, follow_symlinks=False)
                        if not os.path.samestat(live, saved):
                            raise StorageError("unexpected hard link to npm replacement")
                        os.unlink(filename, dir_fd=backup)
                    elif saved.st_nlink != 1:
                        raise StorageError("unsafe hard-linked npm replacement")
                    elif info.st_ino == previous_index:
                        _regular_file_stat(archives, filename)
                        os.replace(filename, filename, src_dir_fd=backup, dst_dir_fd=archives)
                    else:
                        os.unlink(filename, dir_fd=backup)
                os.fsync(archives)
                os.fsync(backup)
            finally:
                os.close(archives)

    def _verify_destination(self) -> None:
        if self._identity is None or self._private_identity is None:
            raise RuntimeError("npm store is not open")
        current_fd = _open_absolute_directory(self.dst, create_leaf=False)
        try:
            current = os.fstat(current_fd)
            if (current.st_dev, current.st_ino) != self._identity:
                raise StorageError("npm destination was replaced while the store was open")
        finally:
            os.close(current_fd)
        private_fd = _open_absolute_directory(self.private, create_leaf=False)
        try:
            current_private = os.fstat(private_fd)
            if (current_private.st_dev, current_private.st_ino) != self._private_identity:
                raise StorageError("npm private directory was replaced while the store was open")
        finally:
            os.close(private_fd)
        marker = self._read_marker()
        if marker is None:
            raise StorageError("npm ownership marker is missing")
        self._validate_marker(marker)

    def _open_directory(self, parts: tuple[str, ...], *, create: bool) -> int:
        dst_fd, _, _ = self._require_open()
        directory_fd = os.dup(dst_fd)
        try:
            for part in parts:
                _validate_component(part)
                try:
                    next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, mode=0o755, dir_fd=directory_fd)
                    except FileExistsError:
                        pass
                    next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = next_fd
            return directory_fd
        except Exception:
            os.close(directory_fd)
            raise

    def _open_managed(self, path: str) -> tuple[int, os.stat_result]:
        parts, _ = _managed_path(path)
        parent_fd = self._open_directory(parts[:-1], create=False)
        try:
            descriptor = os.open(parts[-1], _FILE_FLAGS, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        result = os.fstat(descriptor)
        if not stat.S_ISREG(result.st_mode) or result.st_nlink != 1:
            os.close(descriptor)
            raise StorageError(f"refusing unsafe npm storage file: {path}")
        return descriptor, result

    def read_index(self, name: str) -> dict[str, Any] | None:
        """Read a bounded package metadata document.

        Args:
            name: Validated scoped or unscoped package name.

        Returns:
            Parsed package object, or ``None`` when it does not exist.
        """
        path = "/".join((*_package_parts(name), "index.json"))
        try:
            descriptor, result = self._open_managed(path)
        except FileNotFoundError:
            return None
        try:
            if result.st_size > _MAX_INDEX_SIZE:
                raise ValueError(f"npm index exceeds {_MAX_INDEX_SIZE} bytes: {name}")
            payload = bytearray()
            while len(payload) <= _MAX_INDEX_SIZE:
                chunk = os.read(descriptor, min(1024 * 1024, _MAX_INDEX_SIZE + 1 - len(payload)))
                if not chunk:
                    break
                payload.extend(chunk)
            if len(payload) > _MAX_INDEX_SIZE:
                raise ValueError(f"npm index exceeds {_MAX_INDEX_SIZE} bytes: {name}")
        finally:
            os.close(descriptor)
        try:
            value = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"npm index is invalid JSON: {name}") from error
        if not isinstance(value, dict):
            raise ValueError(f"npm index must contain an object: {name}")
        return value

    def publish_index(self, name: str, data: dict[str, Any]) -> None:
        """Atomically publish one package metadata document.

        Args:
            name: Validated scoped or unscoped package name.
            data: Complete JSON-compatible package object.

        Returns:
            None.
        """
        if not isinstance(data, dict):
            raise TypeError("npm index data must be a dictionary")
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > _MAX_INDEX_SIZE:
            raise ValueError(f"npm index exceeds {_MAX_INDEX_SIZE} bytes: {name}")
        path = "/".join((*_package_parts(name), "index.json"))
        self._publish_bytes(path, payload)

    def _publish_bytes(self, path: str, payload: bytes) -> None:
        parts, _ = _managed_path(path)
        _, _, staging_fd = self._require_open()
        temporary = f"index.{os.getpid()}.{time.time_ns()}.tmp"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            0o644,
            dir_fd=staging_fd,
        )
        try:
            _write_synced(descriptor, payload)
            with self._mutation_lock:
                self._verify_destination()
                parent_fd = self._open_directory(parts[:-1], create=True)
                try:
                    _regular_file_stat(parent_fd, parts[-1])
                    os.replace(temporary, parts[-1], src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=staging_fd)

    @contextlib.contextmanager
    def stage(self, path: str, *, backup: int | None = None) -> Iterator[BinaryIO]:
        """Stage and atomically publish one verified tarball.

        Args:
            path: Managed tarball path relative to the destination.
            backup: Optional private descriptor returned by replacements().

        Yields:
            Private writable file. A clean context exit publishes it.
        """
        parts, kind = _managed_path(path)
        if kind != "tarball":
            raise ValueError("only npm tarballs can be staged")
        _, _, staging_fd = self._require_open()
        temporary = f"tarball.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
        descriptor = os.open(
            temporary,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=staging_fd,
        )
        stream = os.fdopen(descriptor, "w+b")
        published = False
        try:
            yield stream
            stream.flush()
            self.record_size(stream)
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
            stream.close()
            with self._mutation_lock:
                self._verify_destination()
                parent_fd = self._open_directory(parts[:-1], create=True)
                try:
                    existing = _regular_file_stat(parent_fd, parts[-1])
                    if existing is not None and backup is not None:
                        os.link(parts[-1], parts[-1], src_dir_fd=parent_fd, dst_dir_fd=backup, follow_symlinks=False)
                        saved = os.stat(parts[-1], dir_fd=backup, follow_symlinks=False)
                        if not os.path.samestat(existing, saved) or saved.st_nlink != 2:
                            raise StorageError("npm archive changed during replacement")
                        os.fsync(backup)
                    os.replace(temporary, parts[-1], src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
                    os.fsync(parent_fd)
                    published = True
                finally:
                    os.close(parent_fd)
        finally:
            if not stream.closed:
                stream.close()
            if not published:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=staging_fd)

    @contextlib.contextmanager
    def open_file(self, path: str) -> Iterator[BinaryIO]:
        """Open one managed file for link-safe reading.

        Args:
            path: Managed index or tarball path relative to the destination.

        Yields:
            Read-only binary stream pinned to a regular single-link file.
        """
        descriptor, _ = self._open_managed(path)
        stream = os.fdopen(descriptor, "rb")
        try:
            yield stream
        finally:
            stream.close()

    def needs_check(self, path: str) -> bool:
        """Check the verified-size attribute of a managed file.

        Args:
            path: Managed index or tarball path relative to the destination.

        Returns:
            Whether the file needs a digest check. Unsupported xattrs return
            ``False`` because routine checking falls back to file presence.
        """
        descriptor, result = self._open_managed(path)
        try:
            try:
                raw_size = os.getxattr(descriptor, _SIZE_XATTR)
            except OSError as error:
                if error.errno in _XATTR_MISSING:
                    return True
                if error.errno in _XATTR_UNSUPPORTED:
                    return False
                raise
            try:
                verified_size = int(raw_size.decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                return True
            return verified_size != result.st_size
        finally:
            os.close(descriptor)

    def has_recorded_size(self, path: str) -> bool:
        """Return whether a file carries a valid mirror-managed size marker.

        Args:
            path: Managed index or tarball path relative to the destination.

        Returns:
            Whether the file has a non-negative decimal ``user.mirror.size``
            value. Missing files and unsupported xattrs return ``False``.
        """
        try:
            descriptor, _ = self._open_managed(path)
        except FileNotFoundError:
            return False
        try:
            try:
                raw_size = os.getxattr(descriptor, _SIZE_XATTR)
            except OSError as error:
                if error.errno in _XATTR_MISSING | _XATTR_UNSUPPORTED:
                    return False
                raise
            try:
                recorded_size = int(raw_size.decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                return False
            return recorded_size >= 0 and raw_size == str(recorded_size).encode("ascii")
        finally:
            os.close(descriptor)

    def record_size(self, file: BinaryIO) -> None:
        """Record the current regular file size after external verification.

        Args:
            file: Open managed file whose digest was just verified.

        Returns:
            None.
        """
        descriptor = file.fileno()
        result = os.fstat(descriptor)
        if not stat.S_ISREG(result.st_mode) or result.st_nlink != 1:
            raise StorageError("refusing to record size for an unsafe file")
        try:
            os.setxattr(descriptor, _SIZE_XATTR, str(result.st_size).encode("ascii"))
        except OSError as error:
            if error.errno not in _XATTR_UNSUPPORTED:
                raise

    def tarballs(self, name: str) -> set[str]:
        """List regular tarballs currently stored for one package.

        Args:
            name: Validated scoped or unscoped package name.

        Returns:
            Managed tarball paths relative to the destination.
        """
        package = _package_parts(name)
        try:
            directory_fd = self._open_directory((*package, "-"), create=False)
        except FileNotFoundError:
            return set()
        result: set[str] = set()
        try:
            for entry in os.scandir(directory_fd):
                if not entry.name.endswith(".tgz"):
                    continue
                _validate_component(entry.name)
                entry_stat = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(entry_stat.st_mode) or entry_stat.st_nlink != 1:
                    raise StorageError(f"refusing unsafe npm tarball: {name}/-/{entry.name}")
                result.add("/".join((*package, "-", entry.name)))
        finally:
            os.close(directory_fd)
        return result

    def _directories(self, parent: int, cursor: str, offset: int) -> Iterator[tuple[str, int]]:
        # Linux readdir buffers entries. Save an earlier directory position
        # as a seek hint and always locate the exact next name before yielding.
        fd = os.open(".", _DIRECTORY_FLAGS, dir_fd=parent)
        try:
            if cursor:
                try:
                    os.stat(cursor, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    # A feed update may have removed the next name between runs.
                    cursor = ""
                    offset = 0
            if offset:
                try:
                    os.lseek(fd, offset, os.SEEK_SET)
                except OSError:
                    offset = 0
            previous = position = offset
            with os.scandir(fd) as entries:
                for index, entry in enumerate(entries):
                    if index % 256 == 0:
                        try:
                            end = os.lseek(fd, 0, os.SEEK_CUR)
                        except OSError:
                            end = 0
                        if end != previous:
                            position, previous = previous, end
                    if cursor and entry.name != cursor:
                        continue
                    cursor = ""
                    if entry.is_symlink():
                        raise StorageError(f"refusing symlink in npm tree: {entry.name}")
                    if entry.is_dir(follow_symlinks=False):
                        yield _validate_component(entry.name), position
        finally:
            os.close(fd)
        if cursor and offset:
            # Directory offsets are only hints and can change after a remount.
            yield from self._directories(parent, cursor, 0)
        elif cursor:
            raise StorageError("npm directory cursor changed during enumeration")

    def iter_packages(self, cursor: str = "", root_offset: int = 0, scope_offset: int = 0) -> Iterator[tuple[str, int, int]]:
        """Walk local packages in filesystem order with bounded memory.

        Args:
            cursor: First package to return on resume.
            root_offset: Earlier position in the destination directory.
            scope_offset: Earlier position inside the cursor's scope.

        Yields:
            A package name and two directory positions for resuming at it.
        """
        if cursor:
            _package_parts(cursor)
        dst_fd, _, _ = self._require_open()
        root, _, member = cursor.partition("/")
        for name, position in self._directories(dst_fd, root, root_offset):
            if name.startswith("."):
                continue
            if not name.startswith("@"):
                yield name, position, 0
                continue
            scope_fd = self._open_directory((name,), create=False)
            try:
                start, offset = (member, scope_offset) if name == root else ("", 0)
                for package, inner in self._directories(scope_fd, start, offset):
                    yield f"{name}/{package}", position, inner
            finally:
                os.close(scope_fd)

    def remove(self, path: str) -> None:
        """Permanently remove one managed file and empty package directories.

        Args:
            path: Managed index or tarball path relative to the destination.

        Returns:
            None. A missing file is an idempotent success.
        """
        parts, _ = _managed_path(path)
        with self._mutation_lock:
            self._verify_destination()
            try:
                parent_fd = self._open_directory(parts[:-1], create=False)
            except FileNotFoundError:
                return
            try:
                existing = _regular_file_stat(parent_fd, parts[-1])
                if existing is None:
                    return
                os.unlink(parts[-1], dir_fd=parent_fd)
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
            self._prune_empty_directories(parts[:-1])

    def _prune_empty_directories(self, parts: tuple[str, ...]) -> None:
        dst_fd, _, _ = self._require_open()
        for length in range(len(parts), 0, -1):
            parent_parts = parts[: length - 1]
            leaf = parts[length - 1]
            parent_fd = os.dup(dst_fd) if not parent_parts else self._open_directory(parent_parts, create=False)
            try:
                try:
                    os.rmdir(leaf, dir_fd=parent_fd)
                    os.fsync(parent_fd)
                except OSError as error:
                    if error.errno in {errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT}:
                        break
                    raise
            finally:
                os.close(parent_fd)


__all__ = ["StorageError", "Store"]
