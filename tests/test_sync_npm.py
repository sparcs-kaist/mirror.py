"""Tests for mirror.sync.npm."""

import asyncio
import base64
import errno
import gzip
import hashlib
import json
import os
import stat
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path

import pytest

from mirror.sync import npm
from mirror.sync.npm import (
    Store,
    Withdrawal,
    archive_paths,
    publish,
    read_index,
    rewrite,
    validate_name,
)


# Destination and storage


@pytest.fixture
def destination(tmp_path: Path) -> Path:
    dst = tmp_path / "npm"
    dst.mkdir()
    private = tmp_path / ".npm.npm"
    private.mkdir(mode=0o700)
    marker = dict(dst=str(dst), dev=dst.stat().st_dev, ino=dst.stat().st_ino)
    (private / "identity.json").write_text(json.dumps(marker))
    return dst


def test_lock_recovery_and_identity(destination):
    with Store(destination) as store:
        store.set("checkpoint", 5)
        with pytest.raises(BlockingIOError), Store(destination):
            pytest.fail("second writer")
        private = store.private
    (destination / "index.json").write_bytes(b"preserved")
    (private / "state.sqlite").write_bytes(b"not sqlite")
    with Store(destination) as store:
        assert store.get("freeze") and store.get("checkpoint") is None
    assert (destination / "index.json").read_bytes() == b"preserved"
    destination.rename(destination.with_name("old"))
    with pytest.raises(FileNotFoundError), Store(destination):
        pytest.fail("missing mount")
    destination.mkdir()
    with pytest.raises(OSError, match="identity"), Store(destination):
        pytest.fail("wrong root")


def test_unowned_and_symlink(destination):
    unrelated = destination / "existing"
    unrelated.touch()
    with pytest.raises(OSError, match="nonempty"), Store(destination):
        pytest.fail("existing content")
    unrelated.unlink()
    os.symlink(destination, destination.parent / ".npm.npm/stage")
    with pytest.raises(OSError, match="staging"), Store(destination):
        pytest.fail("symlink")


def test_incomplete_database_rebuild_preserves_public_tree(destination):
    with Store(destination) as store:
        store.set("cursor", 800)
        store.db.execute("DROP TABLE archives")
        (destination / "package").mkdir()
    with Store(destination) as store:
        assert store.get("freeze") and store.get("inventory")
        assert store.get("cursor") is None
        assert (destination / "package").is_dir()
        assert store.db.execute("SELECT count(*) FROM archives").fetchone() == (0,)


# Registry requests


class Response:
    def __init__(self, status: int, data: bytes, **headers: str) -> None:
        self.status = status
        self.headers = headers
        self.content = self
        self.data = data

    async def iter_chunked(self, size: int):
        for start in range(0, len(self.data), size):
            yield self.data[start:start + size]

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        assert not kwargs["allow_redirects"]
        assert kwargs["headers"]["Accept"] == "application/json"
        yield self


def test_stream_limit_and_validation(destination, monkeypatch):
    monkeypatch.setattr(npm, "MAX_JSON", 64)
    with Store(destination) as store:
        for status, data in [(200, b"x" * 65), (200, b'{"a":0,"a":1}'), (302, b'{}'), (403, b'{}')]:
            response = Response(status, gzip.compress(data), **{"Content-Encoding": "gzip"})
            client = npm.Client(store, response, time.monotonic() + 10)
            with pytest.raises(ValueError):
                asyncio.run(client.catalog())
        response = Response(200, gzip.compress(b'{"x":1}'), **{"Content-Encoding": "gzip"})
        assert asyncio.run(npm.Client(store, response, time.monotonic() + 10).catalog()) == {"x": 1}


def test_rate_limit_survives_restart(destination):
    response = Response(429, b"", **{"Retry-After": "120"})
    with Store(destination) as store:
        with pytest.raises(npm.Pause):
            asyncio.run(npm.Client(store, response, time.monotonic() + 10).catalog())
    with Store(destination) as store:
        client = npm.Client(store, response, time.monotonic() + 10)
        assert client.resume > time.time() + 115
        with pytest.raises(npm.Pause):
            asyncio.run(client.catalog())
        assert client.requests == 0


@pytest.mark.parametrize("delay", ["999999999999", "Fri, 01 Jan 9999 00:00:00 GMT"])
def test_excessive_retry_after_is_bounded_across_restart(destination, delay):
    response = Response(429, b"", **{"Retry-After": delay})
    with Store(destination) as store, pytest.raises(npm.Pause):
        asyncio.run(npm.Client(store, response, time.monotonic() + 10).catalog())
    with Store(destination) as store:
        assert 6 * 86400 < store.get("resume") - time.time() <= 7 * 86400


# Package publication


class ArchiveClient:
    """Serve deterministic archive bytes and expose cancellation checks."""

    def __init__(self, responses: dict[str, bytes]) -> None:
        self.responses = responses
        self.requests: list[str] = []
        self.checks = 0

    def check(self) -> None:
        self.checks += 1

    async def stream(self, url: str):
        self.requests.append(url)
        data = self.responses[url]
        yield data[:2]
        yield data[2:]


class SwappingClient(ArchiveClient):
    """Swap a public directory between archive chunks."""

    def __init__(self, responses: dict[str, bytes], swap) -> None:
        super().__init__(responses)
        self.swap = swap

    async def stream(self, url: str):
        self.requests.append(url)
        data = self.responses[url]
        yield data[:2]
        self.swap()
        yield data[2:]


def make_doc(name: str, versions: dict[str, bytes]) -> tuple[dict, dict[str, bytes]]:
    """Build a complete packument and matching upstream responses."""
    metadata = {}
    responses = {}
    leaf = name.rsplit("/", 1)[-1]
    for version, content in versions.items():
        url = f"https://registry.npmjs.org/{name}/-/{leaf}-{version}.tgz"
        integrity = base64.b64encode(hashlib.sha512(content).digest()).decode("ascii")
        metadata[version] = {
            "name": name,
            "version": version,
            "dist": {"tarball": url, "integrity": f"sha512-{integrity}"},
        }
        responses[url] = content
    return {
        "_id": name,
        "name": name,
        "dist-tags": {"latest": next(reversed(versions))},
        "versions": metadata,
    }, responses


def test_publish_scoped_packument_after_all_archives_are_verified(destination):
    """Publication rewrites URLs only after verified original bytes exist."""
    doc, responses = make_doc("@types/node", {"1.0.0": b"one", "1.1.0-beta-1": b"two"})
    client = ArchiveClient(responses)
    with Store(destination) as store:
        asyncio.run(publish(store, client, "@types/node", doc, "https://mirror.test/npm/"))
        index = read_index(store, "@types/node")
        rows = store.db.execute("SELECT path, size FROM archives ORDER BY path").fetchall()

    assert index is not None
    assert index["versions"]["1.0.0"]["dist"]["tarball"] == (
        "https://mirror.test/npm/@types/node/-/node-1.0.0.tgz"
    )
    assert (destination / "@types/node/-/node-1.0.0.tgz").read_bytes() == b"one"
    assert rows == [
        ("@types/node/-/node-1.0.0.tgz", 3),
        ("@types/node/-/node-1.1.0-beta-1.tgz", 3),
    ]
    assert stat.S_IMODE((destination / "@types/node/index.json").stat().st_mode) == 0o644
    assert stat.S_IMODE((destination / "@types/node/-/node-1.0.0.tgz").stat().st_mode) == 0o644


def test_failed_version_keeps_prior_complete_index(destination):
    """A digest failure leaves the previously published packument intact."""
    initial, initial_responses = make_doc("-", {"1.0.0": b"good"})
    update, update_responses = make_doc("-", {"1.0.0": b"good", "2.0.0": b"expected"})
    update_responses["https://registry.npmjs.org/-/-/--2.0.0.tgz"] = b"wrong"
    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(initial_responses), "-", initial, "https://mirror.test/npm/"))
        before = (destination / "-/index.json").read_bytes()
        with pytest.raises(ValueError, match="digest mismatch"):
            asyncio.run(publish(store, ArchiveClient(update_responses), "-", update, "https://mirror.test/npm/"))
        assert (destination / "-/index.json").read_bytes() == before
        assert not (destination / "-/-/--2.0.0.tgz").exists()


def test_reuses_recorded_archive_and_verify_repairs_corruption(destination):
    """Normal reuse is cheap while explicit verification repairs damage."""
    doc, responses = make_doc("left-pad", {"1.0.0": b"archive"})
    url = next(iter(responses))
    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(responses), "left-pad", doc, "https://mirror.test/npm/"))
        reused = ArchiveClient({})
        asyncio.run(publish(store, reused, "left-pad", doc, "https://mirror.test/npm/"))
        assert reused.requests == []
        path = destination / "left-pad/-/left-pad-1.0.0.tgz"
        path.write_bytes(b"damaged")
        repaired = ArchiveClient({url: b"archive"})
        asyncio.run(publish(store, repaired, "left-pad", doc, "https://mirror.test/npm/", verify=True))
        assert path.read_bytes() == b"archive"
        assert repaired.requests == [url]


def test_digest_change_cannot_replace_prior_public_content(destination):
    """A changed digest at one owned path is retained as a conflict."""
    old, old_responses = make_doc("pkg", {"1.0.0": b"old"})
    changed, changed_responses = make_doc("pkg", {"1.0.0": b"new"})
    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(old_responses), "pkg", old, "https://mirror.test/npm/"))
        path = destination / "pkg/-/pkg-1.0.0.tgz"
        with pytest.raises(ValueError, match="content conflict"):
            asyncio.run(publish(store, ArchiveClient(changed_responses), "pkg", changed, "https://mirror.test/npm/"))
        assert path.read_bytes() == b"old"


def test_prior_index_blocks_changed_digest_after_database_and_archive_loss(destination):
    """Public digest evidence blocks replacement even if state and bytes vanish."""
    old, old_responses = make_doc("pkg", {"1.0.0": b"old"})
    changed, changed_responses = make_doc("pkg", {"1.0.0": b"new"})
    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(old_responses), "pkg", old, "https://mirror.test/npm/"))
        path = destination / "pkg/-/pkg-1.0.0.tgz"
        path.unlink()
        store.db.execute("DELETE FROM archives")
        with pytest.raises(ValueError, match="content conflict"):
            asyncio.run(publish(store, ArchiveClient(changed_responses), "pkg", changed, "https://mirror.test/npm/"))
        assert not path.exists()


def test_withdrawal_requires_explicit_permission(destination):
    """Omitted public versions are guarded independently of archive success."""
    full, responses = make_doc("pkg", {"1.0.0": b"one", "2.0.0": b"two"})
    reduced, _ = make_doc("pkg", {"2.0.0": b"two"})
    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(responses), "pkg", full, "https://mirror.test/npm/"))
        with pytest.raises(Withdrawal):
            asyncio.run(publish(store, ArchiveClient({}), "pkg", reduced, "https://mirror.test/npm/"))


def test_rewrite_uses_only_local_index(destination):
    """URL migration accepts an existing mirror prefix without network reads."""
    doc, responses = make_doc("pkg", {"1.0.0": b"one"})
    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(responses), "pkg", doc, "https://old.test/npm/"))
        local = read_index(store, "pkg")
        assert archive_paths(local) == {"pkg/-/pkg-1.0.0.tgz"}
        client = ArchiveClient({})
        asyncio.run(rewrite(store, client, "pkg", "https://new.test/registry/"))
        rewritten = read_index(store, "pkg")
    assert client.requests == []
    assert rewritten["versions"]["1.0.0"]["dist"]["tarball"] == (
        "https://new.test/registry/pkg/-/pkg-1.0.0.tgz"
    )


@pytest.mark.parametrize("name", ["../x", "@scope/../x", "a/b", "", "@/name", "pkg%2fname"])
def test_rejects_unsafe_package_names(name):
    """Unsafe and ambiguous names never map to filesystem paths."""
    with pytest.raises(ValueError):
        validate_name(name)


def test_rejects_origin_encoding_symlink_and_unsupported_integrity(destination):
    """Trust-boundary failures happen before public metadata replacement."""
    doc, responses = make_doc("pkg", {"1.0.0": b"one"})
    cases = []
    wrong_origin = deepcopy(doc)
    wrong_origin["versions"]["1.0.0"]["dist"]["tarball"] = "https://evil.test/pkg/-/pkg-1.0.0.tgz"
    cases.append(wrong_origin)
    encoded = deepcopy(doc)
    encoded["versions"]["1.0.0"]["dist"]["tarball"] = (
        "https://registry.npmjs.org/%70kg/-/pkg-1.0.0.tgz"
    )
    cases.append(encoded)
    unsupported = deepcopy(doc)
    unsupported["versions"]["1.0.0"]["dist"]["integrity"] = "md5-Zm9v"
    unsupported["versions"]["1.0.0"]["dist"]["shasum"] = hashlib.sha1(b"one").hexdigest()
    cases.append(unsupported)
    null_integrity = deepcopy(doc)
    null_integrity["versions"]["1.0.0"]["dist"]["integrity"] = None
    null_integrity["versions"]["1.0.0"]["dist"]["shasum"] = hashlib.sha1(b"one").hexdigest()
    cases.append(null_integrity)
    malformed_stronger = deepcopy(doc)
    sha1 = base64.b64encode(hashlib.sha1(b"one").digest()).decode("ascii")
    malformed_stronger["versions"]["1.0.0"]["dist"]["integrity"] = (
        f"sha512-invalid sha1-{sha1}"
    )
    cases.append(malformed_stronger)
    control_url = deepcopy(doc)
    control_url["versions"]["1.0.0"]["dist"]["tarball"] = (
        "https://registry.npmjs.org/pkg/-/pkg-1.0.0.tgz\n"
    )
    cases.append(control_url)
    with Store(destination) as store:
        for case in cases:
            with pytest.raises(ValueError):
                asyncio.run(publish(store, ArchiveClient(responses), "pkg", case, "https://mirror.test/npm/"))
        (destination / "pkg").symlink_to(destination, target_is_directory=True)
        with pytest.raises(OSError, match="Unsafe directory"):
            asyncio.run(publish(store, ArchiveClient(responses), "pkg", doc, "https://mirror.test/npm/"))


def test_rejects_hardlinked_public_archive(destination, tmp_path):
    """An archive with ambiguous ownership cannot be reused or replaced."""
    doc, responses = make_doc("pkg", {"1.0.0": b"one"})
    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(responses), "pkg", doc, "https://mirror.test/npm/"))
        archive = destination / "pkg/-/pkg-1.0.0.tgz"
        second_link = tmp_path / "second-link"
        second_link.hardlink_to(archive)
        with pytest.raises(OSError, match="Unsafe npm file"):
            asyncio.run(publish(store, ArchiveClient({}), "pkg", doc, "https://mirror.test/npm/"))


def test_dist_tags_must_reference_a_complete_version(destination):
    """A packument cannot publish dangling metadata references."""
    doc, responses = make_doc("pkg", {"1.0.0": b"one"})
    doc["dist-tags"]["latest"] = "2.0.0"
    with Store(destination) as store, pytest.raises(ValueError, match="dist-tags"):
        asyncio.run(publish(store, ArchiveClient(responses), "pkg", doc, "https://mirror.test/npm/"))


def test_directory_swap_cannot_escape_held_public_descriptor(destination, tmp_path):
    """An intermediate rename cannot redirect an archive or index replacement."""
    initial, initial_responses = make_doc("pkg", {"1.0.0": b"one"})
    update, update_responses = make_doc("pkg", {"1.0.0": b"one", "2.0.0": b"second"})
    outside = tmp_path / "outside"
    outside.mkdir()
    held = destination / "pkg-held"

    def swap() -> None:
        (destination / "pkg").rename(held)
        (destination / "pkg").symlink_to(outside, target_is_directory=True)

    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(initial_responses), "pkg", initial, "https://mirror.test/npm/"))
        client = SwappingClient(update_responses, swap)
        with pytest.raises(OSError, match="Unsafe directory"):
            asyncio.run(publish(store, client, "pkg", update, "https://mirror.test/npm/"))

    assert list(outside.iterdir()) == []
    assert (held / "-/pkg-2.0.0.tgz").read_bytes() == b"second"


def test_rejects_excessive_filename_and_recursive_document(destination):
    """Path and JSON depth limits fail before publication."""
    oversized, responses = make_doc("pkg", {"1" * 250: b"one"})
    recursive, recursive_responses = make_doc("pkg", {"1.0.0": b"one"})
    recursive["cycle"] = recursive
    with Store(destination) as store:
        with pytest.raises(ValueError, match="excessive npm path"):
            asyncio.run(publish(store, ArchiveClient(responses), "pkg", oversized, "https://mirror.test/npm/"))
        with pytest.raises(ValueError, match="recursive|encoded as bounded JSON"):
            asyncio.run(publish(
                store, ArchiveClient(recursive_responses), "pkg", recursive, "https://mirror.test/npm/",
            ))


def test_read_index_rejects_fifo_without_blocking(destination):
    """A special public file is opened nonblocking and rejected by type."""
    with Store(destination) as store:
        (destination / "pkg").mkdir()
        os.mkfifo(destination / "pkg/index.json")
        with pytest.raises(OSError, match="Unsafe npm file"):
            read_index(store, "pkg")


@pytest.mark.parametrize("after_rename", [False, True])
def test_archive_rename_interruption_replays_without_broken_index(destination, monkeypatch, after_rename):
    doc, responses = make_doc("pkg", {"1.0.0": b"verified"})
    replace = os.replace

    def interrupt(src, dst, **kwargs):
        if after_rename:
            replace(src, dst, **kwargs)
        raise OSError(errno.ENOSPC, "No space")

    with Store(destination) as store, monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="No space"):
            asyncio.run(publish(store, ArchiveClient(responses), "pkg", doc, "https://mirror.test/"))
        assert read_index(store, "pkg") is None
        assert not list((store.private / "stage").iterdir())
    with Store(destination) as store:
        retry = ArchiveClient({} if after_rename else responses)
        asyncio.run(publish(store, retry, "pkg", doc, "https://mirror.test/"))
        assert read_index(store, "pkg") is not None
        assert (destination / "pkg/-/pkg-1.0.0.tgz").read_bytes() == b"verified"


def test_lengthless_archive_limit(destination, monkeypatch):
    doc, responses = make_doc("pkg", {"1.0.0": b"oversize"})
    monkeypatch.setattr("mirror.sync.npm.MAX_ARCHIVE_BYTES", 6)
    with Store(destination) as store:
        with pytest.raises(ValueError, match="safety limit"):
            asyncio.run(publish(store, ArchiveClient(responses), "pkg", doc, "https://mirror.test/"))
        assert read_index(store, "pkg") is None
        assert not list((store.private / "stage").iterdir())
