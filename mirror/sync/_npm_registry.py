import base64
import binascii
import hashlib
import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from threading import Lock
from typing import BinaryIO

REGISTRY = "https://registry.npmjs.org"
REPLICATION = "https://replicate.npmjs.com/registry/"
PAGE_SIZE = 256
_METADATA_LIMIT = 128 * 1024 * 1024
_TARBALL_LIMIT = 2 * 1024 * 1024 * 1024
_COMPONENT = re.compile(r"[A-Za-z0-9_~!()*'.+-]{1,255}")
_HASHES = ("sha512", "sha384", "sha256", "sha1")


class RegistryError(ValueError):
    """Invalid or unavailable remote data. The affected package can be retried."""


class Missing(RegistryError):
    """An authoritative registry request returned HTTP 404."""


class RunLimit(Exception):
    """The worker reached the current run's time or request budget."""


class RateLimited(RuntimeError):
    """The registry requested a pause that spans scheduled runs."""

    def __init__(self, until: int) -> None:
        self.until = until
        super().__init__(f"npm rate limited requests until {until}")


def package_name(name: object) -> str:
    """Validate an unescaped npm name before using it in URLs or paths.

    Args:
        name: Registry document identifier.

    Returns:
        The original scoped or unscoped name.
    """
    if not isinstance(name, str) or not name or len(name) > 512:
        raise RegistryError("Invalid npm package name")
    parts = name[1:].split("/") if name.startswith("@") else [name]
    if name.startswith("@") and (len(parts) != 2 or len(parts[0]) > 254):
        raise RegistryError("Invalid npm package scope")
    if any(not _COMPONENT.fullmatch(part) or part in (".", "..") for part in parts):
        raise RegistryError("Unsafe npm package path")
    return name


def _digest(dist: dict) -> tuple[str, bytes]:
    if "integrity" not in dist:
        value = dist.get("shasum")
        if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{40}", value):
            raise RegistryError("Missing or invalid npm digest")
        return "sha1", bytes.fromhex(value)
    integrity = dist["integrity"]
    if not isinstance(integrity, str):
        raise RegistryError("Invalid npm integrity field")
    for algorithm in _HASHES:
        for token in integrity.split():
            prefix, _, encoded = token.partition("-")
            if prefix == algorithm:
                try:
                    digest = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise RegistryError("Invalid npm integrity digest") from exc
                if len(digest) != hashlib.new(algorithm).digest_size:
                    raise RegistryError("Incorrect npm digest length")
                return algorithm, digest
    raise RegistryError("No supported npm integrity digest")


@dataclass(frozen=True)
class Tarball:
    """Validated local path and expected content of a registry tarball."""

    path: str
    algorithm: str
    digest: bytes

    @property
    def url(self) -> str:
        """Return the canonical registry URL for a verified relative path."""
        return f"{REGISTRY}/{self.path}"

    def matches(self, file: BinaryIO) -> bool:
        """Hash an existing archive without loading it into memory.

        Args:
            file: Open archive at offset zero.

        Returns:
            Whether the full archive matches the registry digest.
        """
        digest = hashlib.new(self.algorithm)
        for block in iter(lambda: file.read(256 * 1024), b""):
            digest.update(block)
        return digest.digest() == self.digest


def parse_files(name: str, document: dict, *, local: bool = False) -> dict[str, Tarball]:
    """Validate metadata and map versions to normalized archive references.

    Args:
        name: Expected package name.
        document: Full npm package document.
        local: Allow previously rewritten URL prefixes on local metadata.
            Only validated suffixes are used to reconstruct upstream URLs.

    Returns:
        Archives indexed by version.
    """
    package_name(name)
    versions = document.get("versions")
    if document.get("name") != name or not isinstance(versions, dict) or not versions:
        raise RegistryError("Missing or inconsistent npm versions")
    _revision(document.get("_rev"))
    files = {}
    paths = {}
    for version, item in versions.items():
        if not isinstance(item, dict) or not isinstance(item.get("dist"), dict):
            raise RegistryError("Missing npm distribution")
        dist = item["dist"]
        url = dist.get("tarball")
        if not isinstance(url, str) or any(char.isspace() or ord(char) < 32 for char in url):
            raise RegistryError("Invalid npm tarball URL")
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError as exc:
            raise RegistryError("Malformed npm tarball URL") from exc
        if parsed.scheme != "https" or not parsed.netloc or "@" in parsed.netloc or "?" in url or "#" in url:
            raise RegistryError("Unsafe npm tarball URL")
        if not local and parsed.netloc != "registry.npmjs.org":
            raise RegistryError("Unexpected npm tarball host")
        path = urllib.parse.unquote(parsed.path)
        filename = path.rsplit("/", 1)[-1]
        relative = f"{name}/-/{filename}"
        if not _COMPONENT.fullmatch(filename) or not filename.endswith(".tgz") or not path.endswith("/" + relative):
            raise RegistryError("Invalid npm tarball path")
        if not local and path != "/" + relative:
            raise RegistryError("Unexpected npm tarball prefix")
        archive = Tarball(relative, *_digest(dist))
        if relative in paths and paths[relative] != archive:
            raise RegistryError("Conflicting npm tarball digests")
        files[version] = paths[relative] = archive
    return files


def _validate_origin(url: str, origin: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != origin or parsed.fragment:
        raise RegistryError("Unexpected npm endpoint")


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: BinaryIO, code: int, msg: str, headers: object, newurl: str) -> urllib.request.Request | None:
        _validate_origin(newurl, urllib.parse.urlsplit(req.full_url).netloc)
        if req.data is not None:
            raise RegistryError("Refusing a redirect that could discard npm lookup keys")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _retry_after(value: str | None, attempt: int) -> float:
    if value:
        if value.isdigit() and len(value) < 12:
            return float(value)
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
    return float(2 ** attempt)


class Registry:
    """Share one time and request budget across the mirror's download threads."""

    def __init__(self, deadline: float | None = None, requests: int | None = None) -> None:
        self.deadline = deadline
        self.requests = requests
        self._lock = Lock()
        self._retry_at = 0.0
        self._opener = urllib.request.build_opener(_Redirect())

    def check_budget(self) -> None:
        """Stop before starting another unit if this run has expired."""
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise RunLimit

    def _request(self, url: str | urllib.request.Request, archive: Tarball | None = None, output: BinaryIO | None = None) -> bytes:
        limit = _TARBALL_LIMIT if archive else _METADATA_LIMIT
        for attempt in range(3):
            self.check_budget()
            with self._lock:
                retry_at = self._retry_at
                if self.requests is not None:
                    if self.requests <= 0:
                        raise RunLimit
                    self.requests -= 1
            pause = math.ceil(retry_at - time.time())
            if pause > 60 or (pause > 0 and self.deadline is not None and time.monotonic() + pause >= self.deadline):
                raise RateLimited(math.ceil(retry_at))
            if pause > 0:
                time.sleep(pause)
                self.check_budget()
            if output is not None:
                output.seek(0)
                output.truncate()
            delay = float(2 ** attempt)
            try:
                with self._opener.open(url, timeout=30) as response:
                    return self._read(response, limit, archive, output)
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 404:
                    raise Missing("npm document or archive unavailable") from exc
                if exc.code != 429 and exc.code < 500:
                    raise RegistryError(f"npm returned HTTP {exc.code}") from exc
                delay = _retry_after(exc.headers.get("Retry-After"), attempt)
                reason = f"HTTP {exc.code}"
                if exc.code == 429:
                    with self._lock:
                        self._retry_at = max(self._retry_at, time.time() + delay)
                        if attempt == 2 or delay > 60:
                            raise RateLimited(math.ceil(self._retry_at)) from exc
                    continue
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError) as exc:
                reason = type(getattr(exc, "reason", exc)).__name__
            if attempt == 2 or delay > 60:
                raise RegistryError(f"npm request failed or rate limited ({reason})")
            if self.deadline is not None and time.monotonic() + delay >= self.deadline:
                raise RunLimit
            time.sleep(delay)
        raise RegistryError("npm retry limit exceeded")

    def _read(self, response: http.client.HTTPResponse, limit: int, archive: Tarball | None, output: BinaryIO | None) -> bytes:
        length = response.getheader("Content-Length")
        if length is not None and (not length.isdecimal() or len(length) > 12 or int(length) > limit):
            raise RegistryError("Invalid npm response length")
        digest = hashlib.new(archive.algorithm) if archive else None
        body = bytearray()
        received = 0
        end = time.monotonic() + (1800 if archive else 120)
        while True:
            self.check_budget()
            if time.monotonic() >= end:
                raise TimeoutError("npm response exceeded its time limit")
            block = response.read(256 * 1024)
            if not block:
                break
            received += len(block)
            if received > limit:
                raise RegistryError("Oversized npm response")
            if output is not None and digest is not None:
                output.write(block)
                digest.update(block)
            else:
                body.extend(block)
        if length is not None and received != int(length):
            raise RegistryError("Truncated npm response")
        if digest and archive and digest.digest() != archive.digest:
            raise RegistryError("npm tarball failed integrity verification")
        return bytes(body)

    def download(self, archive: Tarball, output: BinaryIO) -> None:
        """Stream an archive into private staging and verify its digest.

        Args:
            archive: Validated tarball reference.
            output: Seekable file to replace on retries.

        Returns:
            None on success.
        """
        _validate_origin(archive.url, "registry.npmjs.org")
        self._request(archive.url, archive, output)

    def _json(self, url: str | urllib.request.Request) -> dict:
        try:
            result = json.loads(self._request(url))
        except (ValueError, RecursionError) as exc:
            if isinstance(exc, RegistryError):
                raise
            raise RegistryError("Malformed npm metadata") from exc
        if not isinstance(result, dict):
            raise RegistryError("Expected npm JSON object")
        return result

    def document(self, name: str) -> dict:
        """Fetch a complete package document from the registry.

        Args:
            name: Package identifier, including optional scope.

        Returns:
            The current registry document.
        """
        key = urllib.parse.quote(package_name(name), safe="@")
        return self._json(f"{REGISTRY}/{key}")

    def status(self) -> tuple[int, int]:
        """Return the latest sequence and estimated catalog size."""
        data = self._json(REPLICATION)
        return _number(data.get("update_seq")), _number(data.get("doc_count"))

    def catalog(self, after: str, limit: int) -> tuple[list[tuple[str, str]], bool]:
        """Read a page after an exclusive cursor using npm's inclusive startkey.

        Args:
            after: Previously completed key or the empty string.
            limit: Maximum entries returned.

        Returns:
            Name/revision pairs and whether the page reached the end.
        """
        params = {"limit": str(limit + 1)}
        if after:
            params["startkey"] = json.dumps(after)
        rows = self._json(REPLICATION + "_all_docs?" + urllib.parse.urlencode(params)).get("rows")
        if not isinstance(rows, list) or len(rows) > limit + 1:
            raise RegistryError("Invalid npm catalog page")
        entries = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("value"), dict):
                raise RegistryError("Invalid npm catalog entry")
            entries.append((package_name(row.get("id")), _revision(row["value"].get("rev"))))
        end = len(entries) < limit + 1
        if entries and entries[0][0] == after:
            entries.pop(0)
        if len({name for name, _ in entries}) != len(entries) or after in dict(entries):
            raise RegistryError("Duplicate npm catalog key")
        return entries[:limit], end

    def lookup(self, names: list[str]) -> set[str]:
        """Look up a bounded set of local package names during reconciliation.

        Args:
            names: Local names to query.

        Returns:
            Names that still have a live upstream record.
        """
        if not names:
            return set()
        if len(names) > PAGE_SIZE:
            raise RegistryError("Too many npm lookup keys")
        # The replication service rejects some valid pages as GET query
        # strings. Send the keys in the supported read-only POST body.
        request = urllib.request.Request(
            REPLICATION + "_all_docs",
            data=json.dumps({"keys": [package_name(name) for name in names]}, separators=(",", ":")).encode(),
            headers={"Content-Type": "application/json"},
        )
        rows = self._json(request).get("rows")
        if not isinstance(rows, list):
            raise RegistryError("Invalid npm key lookup")
        found = set()
        for row in rows:
            if not isinstance(row, dict):
                raise RegistryError("Invalid npm lookup entry")
            if row.get("error") == "not_found":
                continue
            name = package_name(row.get("id"))
            if name not in names or name in found:
                raise RegistryError("Inconsistent npm key lookup")
            found.add(name)
        return found

    def changes(self, since: int, target: int) -> tuple[dict[str, tuple[str, bool]], int]:
        """Read changes up to a fixed sequence, coalescing repeated IDs.

        Args:
            since: Last committed sequence.
            target: Upper bound for the current pass.

        Returns:
            Latest revision and deletion flag per name and the next cursor.
        """
        data = self._json(f"{REPLICATION}_changes?since={since}&limit={PAGE_SIZE}")
        last = _number(data.get("last_seq"))
        rows = data.get("results")
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE or not since <= last:
            raise RegistryError("Invalid npm change feed")
        changes = {}
        previous = since
        for row in rows:
            if not isinstance(row, dict):
                raise RegistryError("Invalid npm change entry")
            seq = _number(row.get("seq"))
            if not previous < seq <= last:
                raise RegistryError("Inconsistent npm change sequence")
            previous = seq
            if seq <= target:
                name = package_name(row.get("id"))
                revisions = row.get("changes")
                if not isinstance(revisions, list) or not revisions or not isinstance(revisions[0], dict):
                    raise RegistryError("Missing npm change revision")
                changes[name] = (_revision(revisions[0].get("rev")), row.get("deleted") is True)
        if last <= since < target:
            raise RegistryError("npm change feed stalled before target")
        return changes, min(last, target)


def _number(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise RegistryError("Invalid npm sequence or count")
    return value


def _revision(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", value):
        raise RegistryError("Invalid npm revision")
    return value
