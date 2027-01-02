"""Built-in npm registry synchronization."""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import errno
import fcntl
import hashlib
import json
import logging
import os
import random
import re
import shutil
import signal
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
import zlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import aiohttp

import mirror
import mirror.plugin
import mirror.socket.worker
import mirror.structure
import mirror.sync
from mirror.toolbox import parse_iso_duration

REGISTRY = "https://registry.npmjs.org"

SCHEMA = """
CREATE TABLE state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE packages(name TEXT PRIMARY KEY, observed TEXT, revision TEXT, generation INTEGER DEFAULT 0);
CREATE INDEX generation ON packages(generation,name);
CREATE TABLE retry(name TEXT PRIMARY KEY, reason TEXT, attempts INTEGER, due REAL, first REAL,
                   kind TEXT NOT NULL DEFAULT 'unknown');
CREATE INDEX due ON retry(due,name);
CREATE INDEX oldest ON retry(first);
CREATE TABLE archives(path TEXT PRIMARY KEY, name TEXT NOT NULL, digest TEXT, size INTEGER);
CREATE INDEX owner ON archives(name);
PRAGMA user_version=2;
"""


class Store:
    """Hold the exclusive lock for one provisioned destination."""

    def __init__(self, dst: Path) -> None:
        self.dst = dst
        self.private = dst.with_name(f".{dst.name}.npm")
        self.run_id = uuid.uuid4().hex
        self.db: sqlite3.Connection

    def check(self) -> None:
        """Reject changed or unsafe paths before writing."""
        for root in (self.dst, self.private):
            if root.resolve(strict=True) != root or not root.is_dir():
                raise OSError("Unsafe npm root")
        target = self.dst.stat()
        private = self.private.stat()
        if not os.path.samestat(target, os.fstat(self.fd)) or private.st_dev != target.st_dev:
            raise OSError("Wrong npm volume")
        if private.st_uid != os.geteuid() or stat.S_IMODE(private.st_mode) != 0o700:
            raise OSError("Private npm directory must be owner-only (0700)")
        if target.st_uid != os.geteuid() or target.st_mode & 0o022:
            raise OSError("Unsafe destination owner or permissions")
        marker = self.private / "identity.json"
        if not stat.S_ISREG(marker.lstat().st_mode) or marker.stat().st_size > 4096:
            raise OSError("Invalid npm marker")
        identity = dict(dst=str(self.dst), dev=target.st_dev, ino=target.st_ino)
        try:
            recorded = json.loads(marker.read_bytes())
        except (ValueError, RecursionError) as exc:
            raise OSError("Invalid npm marker") from exc
        if recorded != identity:
            raise OSError("Destination identity changed")
        stage = self.private / "stage"
        if stage.is_symlink() or (stage.exists() and stage.stat().st_dev != target.st_dev):
            raise OSError("Unsafe staging directory")

    def space(self, size: int) -> None:
        """Require room for a pending write and SQLite recovery.

        Args:
            size: Additional bytes needed.
        """
        for path in (self.dst, self.private):
            if shutil.disk_usage(path).free < size + 64 * 1024**2:
                raise OSError("Insufficient npm headroom")

    def __enter__(self) -> "Store":
        self.fd = os.open(self.dst, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.check()
            if (self.private / "IDENTITY.JSON").exists():
                raise OSError("npm requires a case-sensitive volume")
            self.space(0)
            self._open()
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *args: object) -> None:
        try:
            if hasattr(self, "db"):
                self.db.close()
        finally:
            os.close(self.fd)

    def _open(self) -> None:
        path = self.private / "state.sqlite"
        initialized = self.private / "initialized"
        for item in self.private.iterdir():
            if item.is_symlink() or (item.name.startswith("state.sqlite") and
                                     (not item.is_file() or item.stat().st_nlink != 1)):
                raise OSError("Unsafe private npm state")
        if not initialized.exists():
            with os.scandir(self.fd) as entries:
                if next(entries, None) is not None:
                    raise OSError("Refusing unexplained nonempty destination")
        stage = self.private / "stage"
        stage.mkdir(mode=0o700, exist_ok=True)
        stage_fd = os.open(stage, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            info = os.fstat(stage_fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise OSError("Unsafe npm staging permissions")
            with os.scandir(stage_fd) as entries:
                for item in entries:
                    if item.name.startswith(("npm-index-", "npm-archive-")) and item.is_file(follow_symlinks=False):
                        os.unlink(item.name, dir_fd=stage_fd)
        finally:
            os.close(stage_fd)
        if path.exists():
            self.db = sqlite3.connect(path, isolation_level=None)
            try:
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 1, 2):
                    raise OSError("Unsupported npm database schema")
                if version in (1, 2):
                    required = {"state", "packages", "retry", "archives", "generation", "due", "oldest", "owner"}
                    objects = {row[0] for row in self.db.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
                    )}
                    if required <= objects and self.db.execute("PRAGMA quick_check(1)").fetchone() == ("ok",):
                        if not initialized.exists():
                            raise OSError("Missing npm initialization marker")
                        if version == 1:
                            with self.db:
                                self.db.execute("BEGIN")
                                self.db.execute("ALTER TABLE retry ADD COLUMN kind TEXT NOT NULL DEFAULT 'unknown'")
                                self.db.execute("PRAGMA user_version=2")
                        return
                    logging.error("Quarantining incomplete or inconsistent npm database")
            except sqlite3.DatabaseError as exc:
                if getattr(exc, "sqlite_errorcode", None) not in (11, 26) and str(exc) not in (
                    "file is not a database", "database disk image is malformed"
                ):
                    raise
                logging.error("Quarantining corrupt npm state: %s", exc)
            self.db.close()
        if initialized.exists() or path.exists():
            for suffix in ("", "-journal", "-wal", "-shm"):
                item = self.private / (path.name + suffix)
                if item.exists():
                    item.rename(self.private / (self.run_id + suffix))
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript("BEGIN;" + SCHEMA)
        self.set("freeze", initialized.exists())
        self.set("inventory", initialized.exists())
        self.db.commit()
        initialized.touch(mode=0o600, exist_ok=True)
        fd = os.open(self.private, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def get(self, key: str, default: Any = None) -> Any:
        """Read one checkpoint.

        Args:
            key: State key.
            default: Value if absent.

        Returns:
            Decoded checkpoint or default.
        """
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value: Any) -> None:
        """Persist a checkpoint in the current transaction.

        Args:
            key: State key.
            value: JSON-compatible checkpoint.
        """
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))


CATALOG = "https://replicate.npmjs.com/registry/"
MAX_JSON = 64 * 1024**2


class NotFound(ValueError):
    """Public metadata or archive was not found."""


class Pause(Exception):
    """Stop the session without committing unfinished work."""


class DeadlineReached(Pause):
    """The current worker time slice has ended."""


class InvalidCursor(ValueError):
    """The replication service rejected a cursor."""


def _retry_after(value: str) -> float:
    try:
        if value.isascii() and value.isdecimal():
            until = time.time() + max(1, int(value))
        else:
            until = parsedate_to_datetime(value).timestamp()
        maximum = time.time() + 7 * 86400
        if until > maximum:
            logging.warning("Excessive npm Retry-After, scheduling a probe in seven days")
        return min(until, maximum)
    except (ValueError, TypeError, OverflowError):
        return time.time() + 60


def _object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def _invalid_number(value: str) -> None:
    raise ValueError("Nonfinite JSON value")


class Client:
    """Share one connection pool and rate limit across all npm operations."""

    def __init__(self, store: Store, session: aiohttp.ClientSession, deadline: float) -> None:
        self.store = store
        self.session = session
        self.deadline = deadline
        self.resume = store.get("resume", 0)
        self.requests = self.errors = self.limited = self.bytes = 0

    def check(self) -> None:
        """Check the current work slice and durable rate limit."""
        if self.resume > time.time():
            raise Pause("Retry-After reached")
        if time.monotonic() >= self.deadline:
            raise DeadlineReached("npm time budget exhausted")

    async def _read(self, url: str, payload: dict | None = None, metadata: bool = True) -> AsyncIterator[bytes]:
        self.check()
        headers = {"Accept": "application/json" if metadata else "application/octet-stream",
                   "Accept-Encoding": "gzip" if metadata else "identity"}
        self.requests += 1
        timeout = aiohttp.ClientTimeout(total=max(0.01, min(300, self.deadline - time.monotonic())),
                                        connect=15, sock_read=30)
        try:
            async with self.session.request(
                "POST" if payload else "GET", url, json=payload, headers=headers,
                allow_redirects=False, auto_decompress=False, timeout=timeout,
            ) as response:
                if response.status != 200:
                    self.errors += 1
                    if response.status == 429:
                        self.limited += 1
                        self.resume = max(self.resume, time.time() + 1, _retry_after(response.headers.get("Retry-After", "")))
                        self.store.set("resume", self.resume)
                        raise Pause("HTTP 429")
                    if response.status == 404:
                        raise NotFound("HTTP 404")
                    if response.status in (400, 410) and url.startswith(CATALOG + "_changes?"):
                        raise InvalidCursor("Rejected npm cursor")
                    raise ValueError(f"HTTP {response.status}")
                encoding = response.headers.get("Content-Encoding", "identity").lower()
                decoder = None
                if encoding == "gzip" and metadata:
                    decoder = zlib.decompressobj(31)
                elif encoding != "identity":
                    raise ValueError("Unexpected content encoding")
                remaining = MAX_JSON
                async for block in response.content.iter_chunked(128 * 1024):
                    self.check()
                    self.bytes += len(block)
                    if decoder:
                        block = decoder.decompress(block, remaining + 1)
                    if metadata:
                        remaining -= len(block)
                        if remaining < 0:
                            raise ValueError("Oversized npm JSON")
                    yield block
                if decoder and (not decoder.eof or decoder.unused_data):
                    raise ValueError("Invalid gzip stream")
        except (aiohttp.ClientError, asyncio.TimeoutError, zlib.error) as exc:
            self.errors += 1
            raise ValueError(type(exc).__name__) from exc

    async def stream(self, url: str) -> AsyncIterator[bytes]:
        """Stream original archive bytes.

        Args:
            url: Validated registry archive URL.

        Yields:
            Compressed tarball chunks.
        """
        if not url.startswith(REGISTRY + "/"):
            raise ValueError("Unexpected archive origin")
        async for block in self._read(url, metadata=False):
            yield block

    async def _json(self, url: str, payload: dict | None = None) -> dict:
        body = bytearray()
        async for block in self._read(url, payload):
            body.extend(block)
        try:
            result = json.loads(body.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_number)
        except RecursionError as exc:
            raise ValueError("Excessive JSON nesting") from exc
        if not isinstance(result, dict):
            raise ValueError("Expected npm object")
        return result

    async def metadata(self, name: str, *, revalidate: bool = False) -> dict:
        """Fetch full registry metadata.

        Args:
            name: Package identifier.
            revalidate: Ask npm to revalidate its cached packument.

        Returns:
            Public packument.
        """
        url = REGISTRY + "/" + quote(name, safe="@")
        return await self._json(url + "?write=true" if revalidate else url)

    async def catalog(self, path: str = "") -> dict:
        """Read a replication endpoint.

        Args:
            path: Relative catalog query.

        Returns:
            Replication response.
        """
        return await self._json(CATALOG + path)

    async def lookup(self, names: list[str]) -> dict[str, str]:
        """Reconcile a bounded set against the catalog.

        Args:
            names: Requested identifiers.

        Returns:
            Current revisions for present keys.
        """
        page = await self._json(CATALOG + "_all_docs", {"keys": names})
        if not isinstance(page.get("rows"), list) or type(page.get("total_rows")) is not int or page["total_rows"] <= 0:
            raise ValueError("Malformed lookup")
        found = {}
        for row in page["rows"]:
            if not isinstance(row, dict) or row.get("key") not in names or row.get("id") != row["key"]:
                raise ValueError("Unexpected lookup key")
            value = row.get("value")
            if not isinstance(value, dict) or not isinstance(value.get("rev"), str) or not value["rev"] or row["key"] in found:
                raise ValueError("Malformed lookup revision")
            found[row["key"]] = value["rev"]
        return found


REGISTRY_HOST = "registry.npmjs.org"
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
_COMPONENT = re.compile(r"[A-Za-z0-9._~-]+")
_VERSION = re.compile(r"[0-9A-Za-z](?:[0-9A-Za-z.+_-]*[0-9A-Za-z])?")
_ALGORITHMS = {"sha512": 4, "sha384": 3, "sha256": 2, "sha1": 1}
_NAME_MAX = 255


class Withdrawal(ValueError):
    """Indicate that publication would withdraw public package content."""


def validate_name(name: str) -> None:
    """Validate an npm package name before mapping it to disk.

    Args:
        name: Package identity from the registry.

    Raises:
        ValueError: If the name cannot be mapped to an unambiguous safe path.
    """
    if not isinstance(name, str) or not name or len(name.encode("utf-8")) > 214:
        raise ValueError("Invalid npm package name")
    parts = name.split("/")
    if name.startswith("@"):
        if len(parts) != 2 or not parts[0][1:] or not _COMPONENT.fullmatch(parts[0][1:]):
            raise ValueError("Invalid scoped npm package name")
        parts = [parts[0][1:], parts[1]]
    elif len(parts) != 1:
        raise ValueError("Invalid unscoped npm package name")
    if not all(
        _COMPONENT.fullmatch(part) and part not in (".", "..") and
        len(part.encode("utf-8")) <= _NAME_MAX
        for part in parts
    ):
        raise ValueError("Unsafe npm package name")


def _relative_parts(relative: str) -> tuple[str, ...]:
    parts = tuple(relative.split("/"))
    if (not parts or any(
        not part or part in (".", "..") or len(part.encode("utf-8")) > _NAME_MAX
        for part in parts
    )):
        raise ValueError("Unsafe or excessive npm path")
    return parts


def _open_directory(root_fd: int, parts: tuple[str, ...], *, create: bool = False) -> int:
    """Open a directory chain relative to an already validated root."""
    descriptor = os.dup(root_fd)
    try:
        for part in parts:
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, mode=0o755, dir_fd=descriptor)
                os.fsync(descriptor)
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise OSError(f"Unsafe directory in npm path: {part}") from exc
                raise
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _open_regular(directory_fd: int, name: str) -> int:
    descriptor = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        dir_fd=directory_fd,
    )
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(descriptor)
        raise OSError(f"Unsafe npm file: {name}")
    return descriptor


def _open_public_parent(store: Any, relative: str, *, create: bool = False) -> tuple[int, str]:
    parts = _relative_parts(relative)
    return _open_directory(store.fd, parts[:-1], create=create), parts[-1]


def _validate_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or not prefix.isascii() or any(ord(char) <= 0x20 or ord(char) == 0x7f for char in prefix):
        raise ValueError("Public npm prefix contains noncanonical characters")
    parsed = urlsplit(prefix)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Public npm prefix must be an HTTPS URL")
    if parsed.port not in (None, 443) or parsed.query or parsed.fragment or not parsed.path.endswith("/"):
        raise ValueError("Invalid public npm prefix")
    if unquote(parsed.path) != parsed.path or any(part in (".", "..") for part in parsed.path.split("/")):
        raise ValueError("Unsafe public npm prefix")
    return prefix


def _expected_archive_path(name: str, version: str, url: object) -> str:
    validate_name(name)
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError(f"Invalid npm version for {name}")
    leaf = name.rsplit("/", 1)[-1]
    # Early npm releases sometimes omitted the prerelease separator on disk.
    if isinstance(url, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[A-Za-z][A-Za-z0-9]*", version):
        legacy = version.replace("-", "", 1)
        if url.endswith(f"/{leaf}-{legacy}.tgz"):
            version = legacy
    relative = f"{name}/-/{leaf}-{version}.tgz"
    _relative_parts(relative)
    return relative


def _parse_digest(dist: dict[str, Any]) -> tuple[str, bytes, str]:
    integrity = dist.get("integrity")
    candidates: list[tuple[int, str, bytes]] = []
    if "integrity" in dist:
        if not isinstance(integrity, str) or not integrity:
            raise ValueError("Archive integrity is invalid")
        for token in integrity.split():
            value = token.split("?", 1)[0]
            algorithm, separator, encoded = value.partition("-")
            if not separator or algorithm not in _ALGORITHMS or not encoded:
                raise ValueError("Archive integrity contains an invalid or unsupported digest")
            try:
                digest = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("Archive integrity contains a malformed digest") from exc
            if len(digest) != hashlib.new(algorithm).digest_size:
                raise ValueError("Archive integrity contains a malformed digest")
            candidates.append((_ALGORITHMS[algorithm], algorithm, digest))
    if candidates:
        _, algorithm, digest = max(candidates)
        return algorithm, digest, f"{algorithm}-{base64.b64encode(digest).decode('ascii')}"
    if "integrity" in dist:
        raise ValueError("Archive integrity has no supported valid digest")
    shasum = dist.get("shasum")
    if isinstance(shasum, str) and re.fullmatch(r"[0-9a-fA-F]{40}", shasum):
        digest = bytes.fromhex(shasum)
        return "sha1", digest, f"sha1-{base64.b64encode(digest).decode('ascii')}"
    raise ValueError("Archive has no supported valid integrity digest")


def _validate_archive_url(url: str, expected: str, *, official: bool) -> None:
    if (not isinstance(url, str) or not url.isascii() or
            any(ord(char) <= 0x20 or ord(char) == 0x7f for char in url)):
        raise ValueError("Archive URL is missing")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or
            parsed.query or parsed.fragment):
        raise ValueError("Unsafe npm archive URL")
    if official and (parsed.hostname != REGISTRY_HOST or parsed.port not in (None, 443)):
        raise ValueError("Archive is not hosted by the official npm registry")
    decoded = unquote(parsed.path)
    matches = decoded == "/" + expected if official else decoded.endswith("/" + expected)
    if not matches or "%" in parsed.path or unquote(decoded) != decoded:
        raise ValueError("Archive URL does not match package and version")


def _validate_document(name: str, doc: dict[str, Any], *, official: bool) -> list[tuple[str, str, dict[str, Any], str, str]]:
    validate_name(name)
    if not isinstance(doc, dict) or doc.get("name") != name:
        raise ValueError("Packument identity does not match catalog identity")
    if "_id" in doc and doc["_id"] != name:
        raise ValueError("Packument _id does not match catalog identity")
    versions = doc.get("versions")
    if not isinstance(versions, dict) or not versions:
        raise ValueError("Packument has no complete versions object")
    archives = []
    paths = set()
    for version, metadata in versions.items():
        if not isinstance(metadata, dict) or metadata.get("name") != name or metadata.get("version") != version:
            raise ValueError("Version metadata identity mismatch")
        dist = metadata.get("dist")
        if not isinstance(dist, dict):
            raise ValueError("Version metadata has no dist object")
        url = dist.get("tarball")
        expected = _expected_archive_path(name, version, url)
        _validate_archive_url(url, expected, official=official)
        if expected in paths:
            raise ValueError("Multiple versions share an archive path")
        paths.add(expected)
        algorithm, _, normalized = _parse_digest(dist)
        archives.append((expected, version, dist, algorithm, normalized))
    tags = doc.get("dist-tags", {})
    if (not isinstance(tags, dict) or
            any(not isinstance(value, str) or value not in versions for value in tags.values())):
        raise ValueError("dist-tags reference an omitted version")
    return archives


def archive_paths(doc: dict[str, Any], *, official: bool = False) -> set[str]:
    """Return validated archive paths referenced by an upstream packument.

    Args:
        doc: Complete packument.
        official: Require canonical upstream archive URLs.

    Returns:
        Canonical archive paths relative to the public destination.
    """
    name = doc.get("name", doc.get("_id")) if isinstance(doc, dict) else None
    if not isinstance(name, str):
        raise ValueError("Packument identity is missing")
    return {path for path, _, _, _, _ in _validate_document(name, doc, official=official)}


def read_index(store: Any, name: str) -> dict[str, Any] | None:
    """Read one safe bounded public packument.

    Args:
        store: Checked npm private/public storage object.
        name: Package name.

    Returns:
        Parsed packument, or None if it is not published.
    """
    store.check()
    validate_name(name)
    try:
        directory_fd, leaf = _open_public_parent(store, f"{name}/index.json")
        try:
            descriptor = _open_regular(directory_fd, leaf)
        finally:
            os.close(directory_fd)
        with os.fdopen(descriptor, "rb") as stream:
            data = stream.read(MAX_INDEX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(data) > MAX_INDEX_BYTES:
        raise ValueError("Published packument exceeds the safety limit")
    try:
        parsed = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Published packument is invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Published packument is not an object")
    return parsed


def _hash_at(directory_fd: int, leaf: str, algorithm: str) -> tuple[bytes, int]:
    digest = hashlib.new(algorithm)
    size = 0
    descriptor = _open_regular(directory_fd, leaf)
    with os.fdopen(descriptor, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.digest(), size


def _decode_normalized_digest(value: str) -> tuple[str, bytes]:
    algorithm, encoded = value.split("-", 1)
    return algorithm, base64.b64decode(encoded, validate=True)


def _record(store: Any, path: str) -> tuple[str, int] | None:
    row = store.db.execute("SELECT digest, size FROM archives WHERE path = ?", (path,)).fetchone()
    if (not row or not isinstance(row[0], str) or "-" not in row[0] or
            type(row[1]) is not int or row[1] < 0):
        return None
    return row[0], row[1]


def _save_record(store: Any, path: str, name: str, digest: str, size: int) -> None:
    store.db.execute(
        "INSERT INTO archives(path, name, digest, size) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET name=excluded.name, digest=excluded.digest, size=excluded.size",
        (path, name, digest, size),
    )


def _matches_at(directory_fd: int, leaf: str, normalized: str) -> tuple[bool, int]:
    algorithm, expected = _decode_normalized_digest(normalized)
    actual, size = _hash_at(directory_fd, leaf, algorithm)
    return actual == expected, size


def _matches_trusted_at(directory_fd: int, leaf: str, digests: set[str]) -> bool:
    for normalized in digests:
        matches, _ = _matches_at(directory_fd, leaf, normalized)
        if not matches:
            return False
    return True


def _open_stage(store: Any) -> int:
    store.check()
    private_fd = os.open(
        store.private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        private = os.fstat(private_fd)
        target = os.fstat(store.fd)
        if (private.st_dev != target.st_dev or private.st_uid != os.geteuid() or
                stat.S_IMODE(private.st_mode) != 0o700):
            raise OSError("Unsafe npm private directory")
        try:
            stage_fd = os.open(
                "stage", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=private_fd,
            )
        except FileNotFoundError:
            os.mkdir("stage", mode=0o700, dir_fd=private_fd)
            os.fsync(private_fd)
            stage_fd = os.open(
                "stage", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=private_fd,
            )
    finally:
        os.close(private_fd)
    stage = os.fstat(stage_fd)
    if stage.st_dev != os.fstat(store.fd).st_dev or stat.S_IMODE(stage.st_mode) != 0o700:
        os.close(stage_fd)
        raise OSError("Unsafe npm staging directory")
    return stage_fd


def _encode_index(doc: dict[str, Any]) -> bytes:
    try:
        payload = json.dumps(
            doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8") + b"\n"
    except (RecursionError, ValueError) as exc:
        raise ValueError("Packument cannot be encoded as bounded JSON") from exc
    if len(payload) > MAX_INDEX_BYTES:
        raise ValueError("Packument exceeds the public index safety limit")
    return payload


async def _ensure_archive(store: Any, client: Any, name: str, relative: str, url: str, normalized: str, verify: bool, trusted: set[str]) -> None:
    directory_fd, leaf = _open_public_parent(store, relative, create=True)
    try:
        record = _record(store, relative)
        trusted = set(trusted)
        if record:
            trusted.add(record[0])
        try:
            existing_fd = _open_regular(directory_fd, leaf)
        except FileNotFoundError:
            existing = None
        else:
            existing = os.fstat(existing_fd)
            os.close(existing_fd)
        if existing is not None:
            current_size = existing.st_size
            if record and record == (normalized, current_size) and not verify and trusted == {normalized}:
                os.close(directory_fd)
                return
            matches, current_size = _matches_at(directory_fd, leaf, normalized)
            if matches:
                if not _matches_trusted_at(directory_fd, leaf, trusted):
                    raise ValueError(f"Verified archive content conflict: {relative}")
                _save_record(store, relative, name, normalized, current_size)
                os.close(directory_fd)
                return
            if trusted and any(_matches_at(directory_fd, leaf, digest)[0] for digest in trusted):
                raise ValueError(f"Verified archive content conflict: {relative}")
    except BaseException:
        os.close(directory_fd)
        raise

    try:
        stage_fd = _open_stage(store)
    except BaseException:
        os.close(directory_fd)
        raise
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="npm-archive-", dir=f"/proc/self/fd/{stage_fd}",
        )
    except BaseException:
        os.close(stage_fd)
        os.close(directory_fd)
        raise
    temporary_leaf = os.path.basename(temporary_name)
    algorithm, expected = _decode_normalized_digest(normalized)
    digest = hashlib.new(algorithm)
    size = 0
    try:
        with os.fdopen(descriptor, "wb") as stream:
            async for chunk in client.stream(url):
                client.check()
                if not isinstance(chunk, bytes) or not chunk:
                    raise ValueError("Archive stream yielded invalid data")
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise ValueError(f"Archive exceeds the safety limit: {relative}")
                store.space(size)
                digest.update(chunk)
                stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        if digest.digest() != expected:
            raise ValueError(f"Archive digest mismatch: {relative}")
        if trusted and not _matches_trusted_at(stage_fd, temporary_leaf, trusted):
            raise ValueError(f"Verified archive content conflict: {relative}")
        os.chmod(temporary_leaf, 0o644, dir_fd=stage_fd)
        store.check()
        os.replace(
            temporary_leaf, leaf, src_dir_fd=stage_fd, dst_dir_fd=directory_fd,
        )
        temporary_leaf = ""
        os.fsync(directory_fd)
        _save_record(store, relative, name, normalized, size)
    finally:
        try:
            if temporary_leaf:
                os.unlink(temporary_leaf, dir_fd=stage_fd)
        except FileNotFoundError:
            pass
        os.close(stage_fd)
        os.close(directory_fd)


def _atomic_index(store: Any, name: str, doc: dict[str, Any]) -> None:
    validate_name(name)
    payload = _encode_index(doc)
    store.space(len(payload))
    directory_fd, leaf = _open_public_parent(store, f"{name}/index.json", create=True)
    try:
        existing_fd = _open_regular(directory_fd, leaf)
    except FileNotFoundError:
        pass
    except BaseException:
        os.close(directory_fd)
        raise
    else:
        os.close(existing_fd)
    try:
        stage_fd = _open_stage(store)
    except BaseException:
        os.close(directory_fd)
        raise
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix="npm-index-", dir=f"/proc/self/fd/{stage_fd}",
        )
    except BaseException:
        os.close(stage_fd)
        os.close(directory_fd)
        raise
    temporary_leaf = os.path.basename(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_leaf, 0o644, dir_fd=stage_fd)
        store.check()
        os.replace(
            temporary_leaf, leaf, src_dir_fd=stage_fd, dst_dir_fd=directory_fd,
        )
        temporary_leaf = ""
        os.fsync(directory_fd)
    finally:
        try:
            if temporary_leaf:
                os.unlink(temporary_leaf, dir_fd=stage_fd)
        except FileNotFoundError:
            pass
        os.close(stage_fd)
        os.close(directory_fd)


async def publish(store: Any, client: Any, name: str, doc: dict[str, Any], prefix: str, *, verify: bool = False, withdraw: bool = False) -> None:
    """Verify every archive, then atomically publish a complete packument.

    Args:
        store: Checked npm private/public storage object.
        client: Bounded HTTP client.
        name: Catalog package name.
        doc: Complete upstream packument.
        prefix: Public HTTPS mirror prefix.
        verify: Rehash existing archives before reuse.
        withdraw: Permit an already-published version to be omitted.
    """
    store.check()
    prefix = _validate_prefix(prefix)
    archives = _validate_document(name, doc, official=True)
    _encode_index(doc)
    previous = read_index(store, name)
    trusted: dict[str, set[str]] = {}
    if previous is not None and not withdraw:
        old_versions = previous.get("versions")
        new_versions = doc.get("versions")
        if not isinstance(old_versions, dict) or not set(old_versions).issubset(new_versions):
            raise Withdrawal(f"Package update would withdraw versions: {name}")
    if previous is not None:
        for relative, _, _, _, normalized in _validate_document(name, previous, official=False):
            trusted.setdefault(relative, set()).add(normalized)
    try:
        published = copy.deepcopy(doc)
    except RecursionError as exc:
        raise ValueError("Packument contains excessive or recursive structure") from exc
    for relative, version, dist, _, normalized in archives:
        client.check()
        await _ensure_archive(
            store, client, name, relative, dist["tarball"], normalized, verify,
            trusted.get(relative, set()),
        )
        published["versions"][version]["dist"]["tarball"] = prefix + relative
    _atomic_index(store, name, published)


async def rewrite(store: Any, client: Any, name: str, prefix: str) -> None:
    """Rewrite archive URLs in a local packument without an upstream request.

    Args:
        store: Checked npm private/public storage object.
        client: Cancellation/deadline controller. No HTTP method is used.
        name: Published package name.
        prefix: New public HTTPS mirror prefix.
    """
    client.check()
    prefix = _validate_prefix(prefix)
    doc = read_index(store, name)
    if doc is None:
        raise ValueError(f"Package is not published: {name}")
    archives = _validate_document(name, doc, official=False)
    for relative, _, dist, _, _ in archives:
        dist["tarball"] = prefix + relative
    _atomic_index(store, name, doc)


@dataclass(frozen=True)
class Evidence:
    """Current upstream evidence for one candidate."""

    name: str
    fingerprint: str
    paths: tuple[str, ...]
    kind: str
    document: dict[str, Any] | None


def setup_removals(store: Any) -> None:
    """Create npm removal tables in the private state database.

    Args:
        store: Validated npm private-state store.
    """
    store.db.execute(
        """CREATE TABLE IF NOT EXISTS removal_candidates (
               name TEXT PRIMARY KEY,
               fingerprint TEXT,
               checks INTEGER NOT NULL DEFAULT 0,
               last_check_run TEXT,
               status TEXT NOT NULL DEFAULT 'candidate',
               decision_set TEXT,
               withdrawn_at REAL,
               cleanup_after REAL,
               paths TEXT,
               kind TEXT,
               backup TEXT
           )"""
    )
    store.db.execute(
        """CREATE TABLE IF NOT EXISTS removal_sets (
               record_id TEXT PRIMARY KEY,
               identity TEXT NOT NULL,
               created REAL NOT NULL,
               packages INTEGER NOT NULL,
               archives INTEGER NOT NULL,
               bytes INTEGER NOT NULL,
               run_id TEXT NOT NULL,
               status TEXT NOT NULL
           )"""
    )


def mark_candidate(store: Any, name: str) -> None:
    """Record a possible upstream withdrawal without removing content.

    Args:
        store: Npm private-state store.
        name: Canonical npm package name.
    """

    validate_name(name)
    store.db.execute(
        """INSERT INTO removal_candidates(name) VALUES (?)
           ON CONFLICT(name) DO NOTHING""",
        (name,),
    )


def cancel_candidate(store: Any, name: str) -> None:
    """Cancel an uncommitted candidate after it reappears upstream.

    Args:
        store: Npm private-state store.
        name: Canonical npm package name.
    """

    validate_name(name)
    store.db.execute(
        "DELETE FROM removal_candidates WHERE name = ? AND status IN ('candidate', 'confirmed')",
        (name,),
    )


def _validate_policy(policy: Any, doc_count: int) -> dict[str, Any]:
    """Return a complete, bounded policy or raise for an unsafe policy."""
    if policy is None:
        return {"enabled": False, "dry_run": False}
    if not isinstance(policy, dict):
        raise ValueError("npm deletion policy must be an object")
    allowed = {
        "enabled", "dry_run", "approval", "retention_seconds",
        "max_packages_per_set", "max_packages_per_day",
        "max_archives_per_set", "max_archives_per_day",
        "max_bytes_per_set", "max_bytes_per_day",
    }
    if policy.keys() - allowed:
        raise ValueError("npm deletion policy contains unknown settings")
    enabled = policy.get("enabled", False)
    dry_run = policy.get("dry_run", False)
    if type(enabled) is not bool or type(dry_run) is not bool:
        raise ValueError("npm deletion enable and dry-run flags must be boolean")
    if not enabled and not dry_run:
        return {"enabled": False, "dry_run": False}
    if doc_count <= 0:
        raise ValueError("npm deletion requires a complete positive catalog size")
    required = (
        "retention_seconds", "max_packages_per_set", "max_packages_per_day",
        "max_archives_per_set", "max_archives_per_day",
        "max_bytes_per_set", "max_bytes_per_day",
    )
    for key in required:
        value = policy.get(key)
        if type(value) is not int or value <= 0:
            raise ValueError(f"npm deletion {key} must be a positive integer")
    if policy["max_packages_per_set"] > 1000:
        raise ValueError("npm deletion package set limit exceeds the trial ceiling")
    if policy["max_packages_per_day"] > 5000:
        raise ValueError("npm deletion daily package limit exceeds the trial ceiling")
    catalog_limit = doc_count // 1000
    if policy["max_packages_per_set"] > catalog_limit:
        raise ValueError("npm deletion package set limit exceeds 0.1% of the catalog")
    approval = policy.get("approval")
    if approval is not None and (not isinstance(approval, str) or len(approval) != 64):
        raise ValueError("npm deletion approval must be a decision-set identity")
    result = dict(policy)
    result["enabled"] = enabled
    result["dry_run"] = dry_run
    return result


def _candidate_rows(store: Any, statuses: tuple[str, ...]) -> list[tuple[Any, ...]]:
    """Load candidates in deterministic order."""
    placeholders = ",".join("?" for _ in statuses)
    return store.db.execute(
        f"""SELECT name, fingerprint, checks, last_check_run, status,
                   decision_set, withdrawn_at, cleanup_after, paths, kind, backup
            FROM removal_candidates WHERE status IN ({placeholders}) ORDER BY name""",
        statuses,
    ).fetchall()


async def _revalidate_metadata(client: Any, name: str) -> dict:
    """Retry a suspect packument once without treating conflicting responses as deletion."""
    try:
        return await client.metadata(name, revalidate=True)
    except NotFound as exc:
        raise ValueError(f"npm metadata disappeared during revalidation for {name}") from exc


async def _current_metadata(client: Any, name: str) -> dict:
    """Require a fresh catalog check after each read, including during restoration."""
    document = await client.metadata(name)
    for attempt in range(2):
        if not isinstance(document, dict) or document.get("name") != name:
            raise ValueError(f"invalid current npm metadata for {name}")
        expected = (await client.lookup([name])).get(name)
        if not expected:
            break
        if document.get("_rev") == expected:
            return document
        if attempt == 0:
            document = await _revalidate_metadata(client, name)
    raise ValueError(f"catalog and metadata revisions disagree for {name}")


async def _collect_evidence(store: Any, client: Any, name: str, *, retain_document: bool = False) -> Evidence | None:
    """Confirm a candidate with a metadata request and catalog lookup."""

    local = read_index(store, name)
    if local is None:
        return None
    try:
        document = await _current_metadata(client, name)
    except NotFound:
        found = await client.lookup([name])
        if name in found:
            raise ValueError(f"catalog and metadata disagree for {name}")
        paths = tuple(sorted(archive_paths(local)))
        kind = "package"
        document = None
    else:
        local_paths = archive_paths(local)
        current_paths = archive_paths(document, official=True)
        paths = tuple(sorted(local_paths - current_paths))
        if not paths:
            return None
        kind = "versions"
    body = json.dumps(
        {"kind": kind, "name": name, "paths": paths, "revision": document.get("_rev") if document else None},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return Evidence(
        name,
        hashlib.sha256(body).hexdigest(),
        paths,
        kind,
        document if retain_document else None,
    )


def _save_check(store: Any, evidence: Evidence) -> int:
    """Persist one confirmation per distinct invocation."""
    row = store.db.execute(
        "SELECT fingerprint, checks, last_check_run FROM removal_candidates WHERE name = ?",
        (evidence.name,),
    ).fetchone()
    if row is None:
        return 0
    old_fingerprint, checks, last_run = row
    if old_fingerprint != evidence.fingerprint:
        checks = 0
    if last_run != store.run_id:
        checks += 1
    status = "confirmed" if checks >= 2 else "candidate"
    store.db.execute(
        """UPDATE removal_candidates
           SET fingerprint = ?, checks = ?, last_check_run = ?, status = ?,
               decision_set = NULL
           WHERE name = ?""",
        (evidence.fingerprint, checks, store.run_id, status, evidence.name),
    )
    return checks


def _measure(store: Any, evidence: list[Evidence]) -> tuple[int, int]:
    """Return unique owned archive count and bytes, rejecting unknown ownership."""
    paths = {path: item.name for item in evidence for path in item.paths}
    total = 0
    for path in paths:
        row = store.db.execute(
            "SELECT name, size FROM archives WHERE path = ?", (path,)
        ).fetchone()
        if row is None or row[0] != paths[path]:
            raise ValueError(f"npm deletion ownership is unknown for {path}")
        if type(row[1]) is not int or row[1] < 0:
            raise ValueError(f"npm deletion size is unknown for {path}")
        total += row[1]
    return len(paths), total


def _decision_identity(store: Any, policy: dict[str, Any], evidence: list[Evidence], archives: int, size: int) -> str:
    """Build a stable identity for the fully evaluated decision set."""
    target = os.fstat(store.fd)
    normalized_policy = {
        key: policy[key]
        for key in sorted(policy)
        if key not in {"enabled", "dry_run", "approval"}
    }
    body = json.dumps(
        {
            "candidates": [(item.name, item.fingerprint, item.paths) for item in evidence],
            "impact": {"packages": len(evidence), "archives": archives, "bytes": size},
            "policy": normalized_policy,
            "destination": {"dev": target.st_dev, "ino": target.st_ino},
            "generation": store.get("scan_generation", store.get("generation", 0)),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(body).hexdigest()


def _check_limits(store: Any, policy: dict[str, Any], packages: int, archives: int, size: int, now: float) -> None:
    """Reject a complete set before reserving or withdrawing any item."""
    if packages > policy["max_packages_per_set"]:
        raise ValueError("npm deletion package set limit exceeded")
    if archives > policy["max_archives_per_set"]:
        raise ValueError("npm deletion archive set limit exceeded")
    if size > policy["max_bytes_per_set"]:
        raise ValueError("npm deletion byte set limit exceeded")
    recent = store.db.execute(
        """SELECT COALESCE(SUM(packages), 0), COALESCE(SUM(archives), 0),
                  COALESCE(SUM(bytes), 0)
           FROM removal_sets
           WHERE created >= ? AND status IN ('reserved', 'withdrawn', 'interrupted')""",
        (now - 86400,),
    ).fetchone()
    if recent[0] + packages > policy["max_packages_per_day"]:
        raise ValueError("npm deletion daily package limit exceeded")
    if recent[1] + archives > policy["max_archives_per_day"]:
        raise ValueError("npm deletion daily archive limit exceeded")
    if recent[2] + size > policy["max_bytes_per_day"]:
        raise ValueError("npm deletion daily byte limit exceeded")


def _open_quarantine(store: Any) -> int:
    """Open the private quarantine through owner-only directory descriptors."""
    private_fd = os.open(
        store.private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    try:
        private = os.fstat(private_fd)
        if (
            private.st_dev != os.fstat(store.fd).st_dev
            or private.st_uid != os.geteuid()
            or stat.S_IMODE(private.st_mode) != 0o700
        ):
            raise OSError("Unsafe npm private directory")
        try:
            quarantine_fd = os.open(
                "withdrawn",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=private_fd,
            )
        except FileNotFoundError:
            os.mkdir("withdrawn", mode=0o700, dir_fd=private_fd)
            os.fsync(private_fd)
            quarantine_fd = os.open(
                "withdrawn",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=private_fd,
            )
    finally:
        os.close(private_fd)
    info = os.fstat(quarantine_fd)
    if (
        info.st_dev != os.fstat(store.fd).st_dev
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        os.close(quarantine_fd)
        raise OSError("Unsafe npm withdrawal quarantine")
    return quarantine_fd


def _public_index_exists(store: Any, name: str) -> bool:
    """Check an index through its destination-anchored parent descriptor."""

    try:
        directory_fd, leaf = _open_public_parent(store, f"{name}/index.json")
    except FileNotFoundError:
        return False
    try:
        try:
            info = os.stat(leaf, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Unsafe npm public index")
        return True
    finally:
        os.close(directory_fd)


def _withdraw_package(store: Any, item: Evidence, decision: str, now: float, retention: int) -> None:
    """Atomically remove a whole-package public index into private quarantine."""

    directory_fd, index_leaf = _open_public_parent(store, f"{item.name}/index.json")
    quarantine_fd = _open_quarantine(store)
    backup = f"{decision}-{hashlib.sha256(item.name.encode()).hexdigest()}.json"
    try:
        try:
            os.stat(backup, dir_fd=quarantine_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("npm withdrawal backup already exists")
        index_info = os.stat(index_leaf, dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(index_info.st_mode) or index_info.st_nlink != 1:
            raise OSError("Unsafe npm public index")
    except BaseException:
        os.close(directory_fd)
        os.close(quarantine_fd)
        raise
    store.db.execute(
        """UPDATE removal_candidates SET status = 'withdrawing', decision_set = ?,
                   paths = ?, kind = 'package', backup = ?, withdrawn_at = ?, cleanup_after = ?
           WHERE name = ?""",
        (decision, json.dumps(item.paths), backup, now, now + retention, item.name),
    )
    try:
        os.rename(index_leaf, backup, src_dir_fd=directory_fd, dst_dir_fd=quarantine_fd)
        os.fsync(directory_fd)
        os.fsync(quarantine_fd)
    finally:
        os.close(directory_fd)
        os.close(quarantine_fd)


def _finish_withdrawal(store: Any, name: str, retention: float) -> None:
    """Start the full retention window after the public index change is durable."""
    withdrawn = time.time()
    store.db.execute(
        """UPDATE removal_candidates SET status = 'withdrawn', withdrawn_at = ?, cleanup_after = ?
           WHERE name = ? AND status = 'withdrawing'""",
        (withdrawn, withdrawn + retention, name),
    )


async def _withdraw(store: Any, client: Any, prefix: str, item: Evidence, decision: str, now: float, retention: int) -> None:
    """Withdraw public references before scheduling archive cleanup."""

    store.check()
    if item.kind == "package":
        _withdraw_package(store, item, decision, now, retention)
    else:
        if item.document is None:
            raise ValueError(f"npm version withdrawal lacks current metadata: {item.name}")
        store.db.execute(
            """UPDATE removal_candidates SET status = 'withdrawing', decision_set = ?,
                       paths = ?, kind = 'versions', backup = NULL,
                       withdrawn_at = ?, cleanup_after = ? WHERE name = ?""",
            (decision, json.dumps(item.paths), now, now + retention, item.name),
        )
        await publish(store, client, item.name, item.document, prefix, withdraw=True)
    _finish_withdrawal(store, item.name, retention)


def _owned_file(store: Any, relative: str, name: str) -> tuple[int, str] | None:
    """Resolve a regular module-owned archive without following symlinks."""

    row = store.db.execute(
        "SELECT name, digest, size FROM archives WHERE path = ?", (relative,)
    ).fetchone()
    if row is None or row[0] != name:
        raise ValueError(f"npm archive ownership changed: {relative}")
    try:
        directory_fd, leaf = _open_public_parent(store, relative)
    except FileNotFoundError:
        return None
    try:
        try:
            info = os.stat(leaf, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            os.close(directory_fd)
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or row[2] != info.st_size:
            raise ValueError(f"npm archive ownership changed: {relative}")
        if not isinstance(row[1], str) or not _matches_at(directory_fd, leaf, row[1])[0]:
            raise ValueError(f"npm archive digest changed: {relative}")
        return directory_fd, leaf
    except BaseException:
        os.close(directory_fd)
        raise


def _remove_backup(store: Any, value: str | None) -> None:
    """Remove an index quarantine file only from the owned private directory."""
    if not value:
        return
    if Path(value).name != value:
        raise ValueError("unsafe npm withdrawal backup")
    quarantine_fd = _open_quarantine(store)
    try:
        try:
            info = os.stat(value, dir_fd=quarantine_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe npm withdrawal backup")
        os.unlink(value, dir_fd=quarantine_fd)
        os.fsync(quarantine_fd)
    finally:
        os.close(quarantine_fd)


async def _resume_withdrawing(store: Any, client: Any, prefix: str, name: str, fingerprint: str, paths_json: str | None, kind: str | None, backup_value: str | None) -> bool:
    """Resolve a crash around an authorized index replacement or rename."""

    paths = set(json.loads(paths_json or "[]"))
    index_exists = _public_index_exists(store, name)
    active = await _collect_evidence(store, client, name, retain_document=True) if index_exists else None
    evidence = active
    if evidence is None:
        evidence = await _collect_withdrawn_evidence(store, client, name, paths_json)
    if evidence is None or evidence.fingerprint != fingerprint:
        try:
            current = await _current_metadata(client, name)
        except NotFound as exc:
            raise ValueError(f"npm withdrawal evidence changed for {name}") from exc
        await publish(store, client, name, current, prefix, withdraw=False)
        _remove_backup(store, backup_value)
        store.db.execute("DELETE FROM removal_candidates WHERE name = ?", (name,))
        return False

    if kind == "package":
        if not backup_value:
            raise ValueError(f"npm withdrawal has no recovery backup: {name}")
        if Path(backup_value).name != backup_value:
            raise ValueError("unsafe npm withdrawal recovery path")
        quarantine_fd = _open_quarantine(store)
        try:
            try:
                backup_info = os.stat(
                    backup_value, dir_fd=quarantine_fd, follow_symlinks=False
                )
            except FileNotFoundError:
                backup_exists = False
            else:
                if not stat.S_ISREG(backup_info.st_mode) or backup_info.st_nlink != 1:
                    raise OSError("Unsafe npm withdrawal backup")
                backup_exists = True
        finally:
            os.close(quarantine_fd)
        if index_exists and backup_exists:
            raise ValueError(f"ambiguous interrupted npm withdrawal: {name}")
        if index_exists:
            store.check()

            directory_fd, index_leaf = _open_public_parent(store, f"{name}/index.json")
            quarantine_fd = _open_quarantine(store)
            try:
                os.rename(
                    index_leaf, backup_value,
                    src_dir_fd=directory_fd, dst_dir_fd=quarantine_fd,
                )
                os.fsync(directory_fd)
                os.fsync(quarantine_fd)
            finally:
                os.close(directory_fd)
                os.close(quarantine_fd)
        elif not backup_exists:
            raise ValueError(f"lost npm index during withdrawal: {name}")
    elif kind == "versions":
        local = read_index(store, name)
        if local is None:
            raise ValueError(f"lost npm index during version withdrawal: {name}")
        if paths & archive_paths(local):
            if active is None or active.document is None:
                raise ValueError(f"npm version withdrawal lacks recovery metadata: {name}")
            await publish(store, client, name, active.document, prefix, withdraw=True)
    else:
        raise ValueError(f"npm withdrawal has an unknown recovery kind: {name}")
    return True


async def _cleanup(store: Any, client: Any, prefix: str, now: float) -> int:
    """Reconfirm withdrawn content and unlink it after retention."""

    cleaned = 0
    for row in _candidate_rows(store, ("withdrawing", "withdrawn")):
        name, fingerprint, _, _, status, _, started, cleanup_after, paths_json, kind, backup = row
        if status == "withdrawing":
            # An interrupted intent stores the approved duration, not proof
            # that the public index was already removed at that time.
            if started is None or cleanup_after is None or cleanup_after <= started:
                raise ValueError(f"Missing npm retention interval for {name}")
            resumed = await _resume_withdrawing(
                store, client, prefix, name, fingerprint, paths_json, kind, backup
            )
            if resumed:
                _finish_withdrawal(store, name, cleanup_after - started)
            continue
        if cleanup_after is None or cleanup_after > now:
            continue
        evidence = await _collect_withdrawn_evidence(store, client, name, paths_json)
        if evidence is None or evidence.fingerprint != fingerprint:
            current = await _current_metadata(client, name)
            await publish(store, client, name, current, prefix, withdraw=False)
            _remove_backup(store, backup)
            store.db.execute("DELETE FROM removal_candidates WHERE name = ?", (name,))
            continue
        current = read_index(store, name)
        references = archive_paths(current) if current else set()
        paths = json.loads(paths_json or "[]")
        if any(path in references for path in paths):
            raise ValueError(f"withdrawn npm archives remain referenced: {name}")
        store.check()
        for path in paths:
            client.check()
            opened = _owned_file(store, path, name)
            if opened:
                os.close(opened[0])
        for path in paths:
            client.check()
            opened = _owned_file(store, path, name)
            try:
                if opened is not None:
                    directory_fd, leaf = opened
                    os.unlink(leaf, dir_fd=directory_fd)
                    os.fsync(directory_fd)
            finally:
                if opened is not None:
                    os.close(opened[0])
        _remove_backup(store, backup)
        store.db.execute("BEGIN IMMEDIATE")
        try:
            for relative in paths:
                store.db.execute("DELETE FROM archives WHERE path = ?", (relative,))
            store.db.execute("DELETE FROM removal_candidates WHERE name = ?", (name,))
            store.db.commit()
        except BaseException:
            store.db.rollback()
            raise
        cleaned += 1
    return cleaned


async def _collect_withdrawn_evidence(store: Any, client: Any, name: str, paths_json: str | None) -> Evidence | None:
    """Collect evidence after an index has already been withdrawn."""

    paths = tuple(json.loads(paths_json or "[]"))
    try:
        document = await _current_metadata(client, name)
    except NotFound:
        found = await client.lookup([name])
        if name in found:
            raise ValueError(f"catalog and metadata disagree for {name}")
        kind = "package"
        document = None
    else:
        current = read_index(store, name)
        if current is not None and set(paths) & archive_paths(current):
            return None
        if set(paths) & archive_paths(document, official=True):
            return None
        kind = "versions"
    body = json.dumps(
        {"kind": kind, "name": name, "paths": paths, "revision": document.get("_rev") if document else None},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return Evidence(name, hashlib.sha256(body).hexdigest(), paths, kind, document)


async def review_removals(store: Any, client: Any, prefix: str, policy: Any) -> dict[str, Any]:
    """Review, reserve, withdraw, and clean a complete npm decision set.

    Args:
        store: Validated npm private-state store.
        client: Bounded official-registry client.
        prefix: Public mirror URL prefix.
        policy: Explicit npm deletion safety policy.

    Returns:
        A decision summary suitable for an operator dry-run review.
    """
    setup_removals(store)
    doc_count = store.get("doc_count", 0)
    if type(doc_count) is not int or doc_count <= 0:
        doc_count = 0
    clean_policy = _validate_policy(policy, doc_count)
    if store.get("freeze", False):
        return {"status": "frozen", "reason": "state recovery or invalid cursor"}
    if not clean_policy["enabled"] and not clean_policy["dry_run"]:
        return {"status": "disabled"}
    if not store.get("catalog_complete", False) or not store.get("catchup_complete", False):
        return {"status": "incomplete"}

    candidate_count = store.db.execute(
        "SELECT COUNT(*) FROM removal_candidates WHERE status IN ('candidate', 'confirmed')"
    ).fetchone()[0]
    if candidate_count > clean_policy["max_packages_per_set"]:
        raise ValueError("npm deletion package set limit exceeded")

    client.check()
    evidence: list[Evidence] = []
    incomplete: list[str] = []
    for row in _candidate_rows(store, ("candidate", "confirmed")):
        item = await _collect_evidence(store, client, row[0])
        if item is None:
            cancel_candidate(store, row[0])
            continue
        evidence.append(item)
        if _save_check(store, item) < 2:
            incomplete.append(item.name)
    now = time.time()
    cleaned = await _cleanup(store, client, prefix, now) if (
        clean_policy["enabled"] and not clean_policy["dry_run"]
    ) else 0
    if incomplete:
        return {"status": "confirming", "packages": sorted(incomplete), "cleaned": cleaned}
    if not evidence:
        return {"status": "empty", "cleaned": cleaned}

    archives, size = _measure(store, evidence)
    decision = _decision_identity(store, clean_policy, evidence, archives, size)
    summary = {
        "status": "dry-run" if clean_policy["dry_run"] or not clean_policy["enabled"] else "pending",
        "decision_set": decision,
        "packages": len(evidence),
        "archives": archives,
        "bytes": size,
        "cleaned": cleaned,
    }
    _check_limits(store, clean_policy, len(evidence), archives, size, now)
    if clean_policy["dry_run"] or not clean_policy["enabled"]:
        store.db.execute(
            """INSERT INTO removal_sets(record_id, identity, created, packages, archives, bytes, run_id, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'dry-run')
               ON CONFLICT(record_id) DO UPDATE SET created=excluded.created,
                   packages=excluded.packages, archives=excluded.archives,
                   bytes=excluded.bytes, run_id=excluded.run_id, status='dry-run'""",
            (f"dry:{decision}", decision, now, len(evidence), archives, size, store.run_id),
        )
        return summary
    if clean_policy.get("approval") != decision:
        summary["status"] = "approval-required"
        return summary

    # Recheck the complete fixed set before the first public mutation.
    for item in evidence:
        current = await _collect_evidence(store, client, item.name)
        if current is None or current.fingerprint != item.fingerprint:
            raise ValueError("npm deletion decision set changed before withdrawal")
    reservation = f"reserve:{decision}:{store.run_id}"
    store.db.execute("BEGIN IMMEDIATE")
    try:
        prior = store.db.execute(
            "SELECT status, run_id, packages, archives, bytes FROM removal_sets WHERE record_id = ?",
            (f"dry:{decision}",),
        ).fetchone()
        if (prior is None or prior[0] != "dry-run" or prior[1] == store.run_id or
                prior[2:] != (len(evidence), archives, size)):
            store.db.rollback()
            summary["status"] = "dry-run-required"
            return summary
        store.db.execute(
            """INSERT INTO removal_sets
                   (record_id, identity, created, packages, archives, bytes, run_id, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved')""",
            (reservation, decision, now, len(evidence), archives, size, store.run_id),
        )
        updated = store.db.execute(
            """UPDATE removal_sets SET status = 'consumed'
               WHERE record_id = ? AND status = 'dry-run' AND run_id = ?""",
            (f"dry:{decision}", prior[1]),
        ).rowcount
        if updated != 1:
            raise ValueError("npm deletion dry-run approval was already consumed")
        store.db.commit()
    except BaseException:
        if store.db.in_transaction:
            store.db.rollback()
        raise
    try:
        for item in evidence:
            current = await _collect_evidence(
                store, client, item.name, retain_document=True
            )
            if current is None or current.fingerprint != item.fingerprint:
                raise ValueError("npm deletion decision set changed during withdrawal")
            await _withdraw(
                store, client, prefix, current, decision, now,
                clean_policy["retention_seconds"],
            )
    except BaseException:
        store.db.execute(
            "UPDATE removal_sets SET status = 'interrupted' WHERE record_id = ?",
            (reservation,),
        )
        raise
    store.db.execute(
        "UPDATE removal_sets SET status = 'withdrawn' WHERE record_id = ?", (reservation,)
    )
    summary["status"] = "withdrawn"
    return summary


PAGE = 100


def _integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Unsupported npm count or sequence")
    return value


def _field(row: dict, key: str) -> str:
    value = row.get(key) if isinstance(row, dict) else None
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError(f"Invalid replication field: {key}")
    return value


def _catalog_rows(page: dict, boundary: str) -> list[tuple[str, str]]:
    rows = page.get("rows")
    if not isinstance(rows, list) or len(rows) > PAGE:
        raise ValueError("Invalid catalog page")
    result = []
    last = boundary
    for i, row in enumerate(rows):
        name = _field(row, "key")
        revision = _field(row.get("value"), "rev")
        if _field(row, "id") != name:
            raise ValueError("Catalog key mismatch")
        if not i and name == boundary:
            continue
        if name <= last:
            raise ValueError("Non-advancing npm catalog")
        result.append((name, revision))
        last = name
    if not result and not boundary:
        raise ValueError("Empty initial npm catalog")
    return result


def _queue(store: Store, name: str, reason: str, *, kind: str = "unknown") -> None:
    previous = store.db.execute("SELECT attempts FROM retry WHERE name=?", (name,)).fetchone()
    attempts = previous[0] + 1 if previous else 1
    now = time.time()
    delay = min(86400, 60 * 2 ** min(11, attempts - 1)) * random.uniform(0.75, 1)
    store.db.execute(
        """INSERT INTO retry(name,reason,attempts,due,first,kind) VALUES (?,?,?,?,?,?)
           ON CONFLICT(name) DO UPDATE SET reason=excluded.reason, attempts=excluded.attempts,
           due=excluded.due, kind=excluded.kind""",
        (name, reason[:256], attempts, now + delay, now, kind),
    )
    logging.warning("Pending npm package %r: %s", name, reason[:256])


class Sync:
    """Checkpoint whole packages after durable publication or retry."""

    def __init__(self, store: Store, client: Client, prefix: str, concurrency: int) -> None:
        self.store = store
        self.client = client
        self.prefix = prefix
        self.limit = concurrency
        self.processed = 0
        self.decision = {"status": "deferred"}
        setup_removals(store)

    async def _package(self, name: str, revision: str | None) -> None:
        store = self.store
        failure_kind = "unknown"
        try:
            validate_name(name)
            try:
                doc = await self.client.metadata(name)
            except NotFound as exc:
                if read_index(store, name) is not None:
                    raise Withdrawal(str(exc)) from exc
                if revision is None:
                    store.db.execute("DELETE FROM retry WHERE name=?", (name,))
                    return
                raise
            if revision is not None and doc.get("_rev") != revision:
                doc = await _revalidate_metadata(self.client, name)
            actual = _field(doc, "_rev")
            if revision != actual:
                raise ValueError("Catalog and metadata revisions differ")
            failure_kind = "publication"
            await publish(store, self.client, name, doc, self.prefix)
        except DeadlineReached as exc:
            # Only this package is unfinished. Let siblings finish or record
            # their own retries before the caller checkpoints the batch.
            _queue(store, name, str(exc))
        except Withdrawal as exc:
            mark_candidate(store, name)
            _queue(store, name, str(exc), kind="withdrawal")
        except ValueError as exc:
            _queue(store, name, str(exc), kind=failure_kind)
        else:
            cancel_candidate(store, name)
            store.db.execute("UPDATE packages SET revision=? WHERE name=?", (actual, name))
            store.db.execute("DELETE FROM retry WHERE name=?", (name,))
            self.processed += 1

    async def _batch(self, rows: list[tuple[str, str | None]], generation: int) -> None:
        self.client.check()
        with self.store.db as db:
            db.execute("BEGIN")
            db.executemany(
                """INSERT INTO packages(name,observed,generation) VALUES(?,?,?)
                   ON CONFLICT(name) DO UPDATE SET observed=excluded.observed,
                   generation=MAX(generation,excluded.generation)""",
                ((name, rev, generation) for name, rev in rows),
            )
        tasks = [asyncio.create_task(self._package(name, rev)) for name, rev in rows]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _info(self) -> int:
        info = await self.client.catalog()
        count = _integer(info.get("doc_count"))
        if not count:
            raise ValueError("Empty registry")
        self.store.set("doc_count", count)
        return _integer(info.get("update_seq"))

    async def enumerate(self, generation: int) -> None:
        """Process a resumable catalog generation.

        Args:
            generation: Number of the active catalog pass.
        """
        key = self.store.get("key", "")
        while True:
            query = f"_all_docs?limit={PAGE}"
            if key:
                query += "&startkey=" + quote(json.dumps(key), safe="")
            page = await self.client.catalog(query)
            rows = _catalog_rows(page, key)
            if not rows:
                return
            for start in range(0, len(rows), self.limit):
                batch = rows[start:start + self.limit]
                await self._batch(batch, generation)
                key = batch[-1][0]
                with self.store.db:
                    self.store.db.execute("BEGIN")
                    self.store.set("key", key)
                    self.store.set("listed", self.store.get("listed", 0) + len(batch))

    async def bootstrap(self) -> None:
        """Capture the initial cursor before any catalog reads."""
        if self.store.get("cursor") is None:
            self.store.set("listed", 0)
            self.store.set("scan_started", time.time())
            self.store.set("cursor", await self._info())
        if not self.store.get("enumerated"):
            await self.enumerate(1)
            target = await self._info()
            with self.store.db:
                self.store.db.execute("BEGIN")
                self.store.set("target", target)
                self.store.set("enumerated", True)
        if not self.store.get("generation"):
            self.store.set("generation", 1)
        elif self.store.get("catalog_complete") and self.store.get("last_scan") == 0:
            # Older workers left zero after bootstrap. Use the prior catch-up,
            # not the feed timestamp about to be updated in this invocation.
            self.store.set("last_scan", self.store.get("last_feed", 0))

    async def _retry(self) -> None:
        cutoff = time.time()
        while True:
            self.client.check()
            rows = self.store.db.execute(
                "SELECT name FROM retry WHERE due<=? ORDER BY due,name LIMIT ?", (cutoff, PAGE)
            ).fetchall()
            if not rows:
                return
            names = [row[0] for row in rows]
            observed = await self.client.lookup(names)
            for start in range(0, len(names), self.limit):
                await self._batch([(name, observed.get(name)) for name in names[start:start + self.limit]], 0)

    async def _feed(self) -> None:
        store = self.store
        cursor = _integer(store.get("cursor"))
        target = store.get("target")
        if target is None:
            target = await self._info()
            if target < cursor:
                raise InvalidCursor("Registry sequence regressed")
            store.set("target", target)
        target = _integer(target)
        if target < cursor and await self._info() < cursor:
            raise InvalidCursor("Initial registry sequence regressed")
        while cursor < target:
            page = await self.client.catalog(f"_changes?since={cursor}&limit={PAGE}")
            results = page.get("results")
            last = _integer(page.get("last_seq"))
            if not isinstance(results, list) or len(results) > PAGE:
                raise ValueError("Malformed changes page")
            if not results:
                if last < target or last > await self._info():
                    raise ValueError("Unproven empty feed boundary")
                store.set("cursor", last)
                break
            events = []
            for event in results:
                name = _field(event, "id")
                seq = _integer(event.get("seq"))
                changes = event.get("changes")
                if seq <= cursor or not isinstance(changes, list) or len(changes) != 1:
                    raise ValueError("Invalid change event")
                revision = _field(changes[0], "rev")
                if type(event.get("deleted", False)) is not bool:
                    raise ValueError("Invalid deletion event")
                events.append((seq, name, None if event.get("deleted") else revision))
                cursor = seq
            if last != cursor:
                raise ValueError("Inconsistent feed watermark")
            for start in range(0, len(events), self.limit):
                batch = events[start:start + self.limit]
                revisions = {name: rev for _, name, rev in batch}
                await self._batch(list(revisions.items()), 0)
                store.set("cursor", batch[-1][0])
        with store.db:
            store.db.execute("BEGIN")
            store.set("target", None)
            store.set("catchup_complete", True)
            store.set("last_feed", time.time())

    async def synchronize(self, interval: int = 604800, deletion: dict | None = None) -> None:
        """Reserve time for retries, changes and rolling reconciliation.

        Args:
            interval: Target time between completed catalog scans.
            deletion: Optional operator-reviewed withdrawal policy.
        """
        if self.store.get("inventory") or self.store.get("inventory_cursor"):
            self._inventory()
        if await self._rewrite():
            return
        deadline = self.client.deadline
        self.client.deadline = time.monotonic() + 0.15 * (deadline - time.monotonic())
        try:
            await self._retry()
        except (Pause, ValueError) as exc:
            logging.warning("Retry slice interrupted: %s", exc)
        finally:
            self.client.deadline = deadline
        if self.store.get("enumerated"):
            self.client.deadline = time.monotonic() + 0.55 * (deadline - time.monotonic())
        await self.bootstrap()
        self.store.set("catchup_complete", False)
        try:
            await self._feed()
        except Pause:
            if not self.store.get("catalog_complete"):
                raise
        except InvalidCursor:
            with self.store.db:
                self.store.db.execute("BEGIN")
                for key, value in (("freeze", True), ("cursor", None), ("key", ""),
                                   ("target", None), ("enumerated", False), ("scanning", None),
                                   ("catalog_complete", False)):
                    self.store.set(key, value)
            raise
        finally:
            self.client.deadline = deadline
        if not self.store.get("catalog_complete"):
            with self.store.db:
                self.store.db.execute("BEGIN")
                self.store.set("last_scan", self.store.get("last_feed"))
                self.store.set("catalog_complete", True)
            return
        if not self.store.get("scanning") and self.store.get("catchup_complete"):
            await self._review(deletion)
        await self._scan(interval)
        if self.decision["status"] == "deferred" and not self.store.get("scanning"):
            await self._review(deletion)

    async def _review(self, policy: dict | None) -> None:
        if not policy:
            self.decision = {"status": "disabled"}
            return
        # Only a verified revision failing publication outside the decision
        # set is independent. Candidates still require fresh evidence below.
        unknown = self.store.db.execute(
            """SELECT 1 FROM retry AS r LEFT JOIN removal_candidates AS c USING(name)
               WHERE NOT ((r.kind = 'publication' AND c.name IS NULL)
                       OR (r.kind = 'withdrawal' AND c.name IS NOT NULL))
               LIMIT 1"""
        ).fetchone()
        if unknown:
            self.decision = {"status": "incomplete"}
            return
        try:
            self.decision = await review_removals(self.store, self.client, self.prefix, policy)
        except ValueError as exc:
            self.decision = {"status": "blocked", "reason": str(exc)}

    def _inventory_entries(self, fd: int, cursor: list | None) -> Iterator[tuple[str, list, bool]]:
        """Resume at a verified entry in a Linux directory read buffer."""
        info = os.fstat(fd)
        identity = [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
        if cursor and cursor[0] == identity:
            _, start, anchor = cursor
        else:
            start, anchor = 0, None
        end = os.lseek(fd, start, os.SEEK_SET)
        with os.scandir(fd) as entries:
            for entry in entries:
                # scandir reads ahead. Seek to the start of the buffer, then
                # locate the last committed name instead of skipping unread entries.
                offset = os.lseek(fd, 0, os.SEEK_CUR)
                if offset != end:
                    start, end = end, offset
                if anchor and entry.name != anchor:
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    raise OSError("Unexpected npm destination entry")
                yield entry.name, [identity, start, entry.name], bool(anchor)
                anchor = None
        if anchor:
            self.store.set("inventory_cursor", None)
            raise OSError("Lost npm inventory checkpoint")

    def _local_names(self) -> Iterator[tuple[str | None, list]]:
        root, child = self.store.get("inventory_cursor") or (None, None)
        for name, position, resumed in self._inventory_entries(self.store.fd, root):
            if resumed and not child:
                continue
            if not resumed:
                self.client.check()
            if not name.startswith("@"):
                yield name, [position, None]
                continue
            scope = _open_directory(self.store.fd, (name,))
            try:
                for package, subposition, seen in self._inventory_entries(scope, child if resumed else None):
                    if not seen:
                        self.client.check()
                        yield name + "/" + package, [position, subposition]
            finally:
                os.close(scope)
            yield None, [position, None]

    def _inventory(self) -> None:
        db = self.store.db
        names = self._local_names()
        while True:
            batch = []
            cursor = None
            try:
                for name, position in names:
                    if name is not None:
                        validate_name(name)
                        batch.append((name,))
                    cursor = position
                    if len(batch) >= PAGE:
                        break
            finally:
                if cursor:
                    with db:
                        db.execute("BEGIN")
                        db.executemany("INSERT OR IGNORE INTO packages(name) VALUES(?)", batch)
                        self.store.set("inventory_cursor", cursor)
            if len(batch) < PAGE:
                break
        with db:
            db.execute("BEGIN")
            self.store.set("inventory_cursor", None)
            self.store.set("inventory", False)
            if self.store.get("scan_end"):
                self.store.set("inventory_done", True)

    async def _rewrite(self) -> bool:
        store = self.store
        if store.get("prefix") != self.prefix:
            with store.db:
                store.db.execute("BEGIN")
                if store.get("prefix") or store.get("freeze"):
                    store.set("rewrite", "")
                store.set("prefix", self.prefix)
        key = store.get("rewrite")
        if key is None:
            return False
        while True:
            rows = store.db.execute("SELECT name FROM packages WHERE name>? ORDER BY name LIMIT ?", (key, PAGE)).fetchall()
            if not rows:
                store.set("rewrite", None)
                return True
            for (name,) in rows:
                self.client.check()
                try:
                    if read_index(store, name) is not None:
                        await rewrite(store, self.client, name, self.prefix)
                except ValueError as exc:
                    _queue(store, name, str(exc))
                key = name
            store.set("rewrite", key)

    async def _scan(self, interval: int) -> None:
        store = self.store
        generation = store.get("scanning")
        if not generation:
            if time.time() < store.get("last_scan", 0) + interval:
                return
            generation = store.get("generation") + 1
            with store.db:
                store.db.execute("BEGIN")
                store.set("scanning", generation)
                store.set("scan_started", time.time())
                store.set("listed", 0)
                store.set("key", "")
                store.set("inventory_done", False)
                store.set("local_key", "")
                store.set("scan_end", False)
        if not store.get("scan_end"):
            await self.enumerate(generation)
            target = await self._info()
            with store.db:
                store.db.execute("BEGIN")
                store.set("scan_end", True)
                store.set("catchup_complete", False)
                store.set("scan_target", target)
            return
        if not store.get("catchup_complete"):
            return
        if store.get("cursor") < store.get("scan_target"):
            return
        if not store.get("inventory_done"):
            self._inventory()
        key = store.get("local_key")
        while True:
            rows = store.db.execute(
                "SELECT name FROM packages WHERE name>? AND generation<? ORDER BY name LIMIT ?",
                (key, generation, PAGE),
            ).fetchall()
            if not rows:
                break
            names = [row[0] for row in rows]
            found = await self.client.lookup(names)
            for start in range(0, len(names), self.limit):
                batch = [(name, found.get(name)) for name in names[start:start + self.limit]]
                await self._batch(batch, generation)
                key = batch[-1][0]
                store.set("local_key", key)
        with store.db:
            store.db.execute("BEGIN")
            store.set("generation", generation)
            store.set("scanning", None)
            store.set("scan_end", False)
            store.set("last_scan", store.get("scan_started"))


def build_command(package: mirror.structure.Package, hostname: str, runtime: int) -> list[str]:
    """Build the worker command without accessing the destination.

    Args:
        package: Configured npm job.
        hostname: Public DNS name.
        runtime: Watchdog limit in seconds, zero if disabled.

    Returns:
        Worker argument vector.
    """
    settings = package.settings
    if settings.src not in (REGISTRY, REGISTRY + "/"):
        raise ValueError("Expected the official npm registry")
    dst = Path(settings.dst)
    if not dst.is_absolute() or dst.anchor != "/" or len(dst.parts) < 3 or ".." in dst.parts:
        raise ValueError("Unsafe npm destination")
    if not hostname or len(hostname) > 253 or not all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
        for label in hostname.split(".")
    ):
        raise ValueError("Invalid public hostname")
    if not re.fullmatch(r"/(?:[a-zA-Z0-9_-][a-zA-Z0-9._~-]*/)*", package.href):
        raise ValueError("Expected an absolute URL prefix with trailing slash")
    options = settings.options
    if not isinstance(options, dict) or options.keys() - {"concurrency", "scan_interval", "deletion"}:
        raise ValueError("Invalid npm options")
    limit = options.get("concurrency", 16)
    interval = parse_iso_duration(options.get("scan_interval", "P7D"))
    if type(limit) is not int or not 1 <= limit <= 64 or interval <= 0:
        raise ValueError("Invalid concurrency or scan interval")
    budget = min(3000, runtime - 30) if runtime else 3000
    if budget <= 0:
        raise ValueError("Watchdog too short for npm")
    job = dict(dst=str(dst), prefix=f"https://{hostname}{package.href}", concurrency=limit,
               interval=interval, budget=budget, deletion=options.get("deletion"))
    return [sys.executable, "-I", "-m", "mirror.sync.npm", json.dumps(job)]


def execute(package: mirror.structure.Package, logger: logging.Logger, trigger: str = "auto") -> None:
    """Delegate an npm job through the existing worker.

    Args:
        package: Scheduled repository.
        logger: Per-job logger.
        trigger: Source of the invocation.
    """
    try:
        command = build_command(package, mirror.conf.hostname, mirror.conf.max_runtime_seconds)
        log_path = next((h.baseFilename for h in logger.handlers if isinstance(h, logging.FileHandler)), None)
        mirror.socket.worker.execute_command(
            job_id=package.pkgid, sync_method="npm", commandline=command, env={},
            uid=mirror.conf.uid, gid=mirror.conf.gid, log_path=log_path,
        )
    except Exception as exc:
        logger.error("npm delegation failed: %s", exc)
        mirror.sync.on_sync_done(package.pkgid, success=False, returncode=None)


def plugin() -> mirror.plugin.PluginRecord:
    """Return the built-in npm sync descriptor."""
    return mirror.plugin.sync_plugin("npm", execute)


async def run(job: dict) -> int:
    """Run one bounded synchronization with exclusive destination ownership.

    Args:
        job: Validated worker parameters.

    Returns:
        Zero for safe progress, nonzero for unresolved failures.
    """
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    deadline = time.monotonic() + job["budget"]
    limit = job["concurrency"]
    with Store(Path(job["dst"])) as store:
        connector = aiohttp.TCPConnector(limit=limit)
        async with aiohttp.ClientSession(connector=connector, cookie_jar=aiohttp.DummyCookieJar()) as session:
            client = Client(store, session, deadline)
            sync = Sync(store, client, job["prefix"], limit)
            try:
                await sync.synchronize(job["interval"], job.get("deletion"))
            except Pause as exc:
                logging.info("Checkpointed: %s", exc)
            finally:
                backlog = store.db.execute("SELECT count(*) FROM retry").fetchone()[0]
                oldest = store.db.execute("SELECT min(first) FROM retry").fetchone()[0]
                degraded = bool(backlog or client.resume > time.time() or
                                sync.decision["status"] in {"blocked", "frozen", "incomplete"})
                cursor = store.get("cursor")
                target = store.get("target")
                lag = max(0, target - cursor) if target is not None and cursor is not None else None
                listed = store.get("listed", 0)
                remaining = store.get("doc_count", 0) - listed
                eta = None
                if listed and remaining > 0 and (store.get("scanning") or not store.get("enumerated")):
                    eta = round((time.time() - store.get("scan_started")) * remaining / listed)
                logging.info(
                    "last_feed=%s last_success=%s sequence_lag=%s listed=%s listing_eta_seconds=%s "
                    "generation=%s deletion=%s", store.get("last_feed"), store.get("last_success"),
                    lag, listed, eta, store.get("generation"), sync.decision,
                )
                phase = "CATCHING_UP" if store.get("enumerated") else "INITIALIZING"
                if store.get("catchup_complete"):
                    phase = "CAUGHT_UP"
                logging.info(
                    "%s cursor=%s target=%s processed=%d pending=%d oldest=%s requests=%d errors=%d "
                    "429=%d bytes=%d free=%d",
                    "DEGRADED" if degraded else phase, store.get("cursor"), store.get("target"),
                    sync.processed, backlog, oldest, client.requests, client.errors, client.limited,
                    client.bytes, shutil.disk_usage(store.dst).free,
                )
            if not degraded and store.get("catchup_complete") and store.get("rewrite") is None:
                store.set("last_success", time.time())
            return int(degraded)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        sys.exit(asyncio.run(run(json.loads(sys.argv[1]))))
    except asyncio.CancelledError:
        logging.warning("Cancelled, retaining last durable checkpoint")
        sys.exit(1)
    except Exception:
        logging.exception("FAILED npm sync")
        sys.exit(1)
