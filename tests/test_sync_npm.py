"""Tests for mirror.sync.npm."""

import asyncio
import base64
import errno
import gzip
import hashlib
import json
import logging
import os
import stat
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import mirror.plugin
import mirror.structure
from mirror.sync import npm
from mirror.sync.npm import (
    InvalidCursor,
    NotFound,
    Pause,
    REGISTRY,
    Store,
    Sync,
    Withdrawal,
    _catalog_rows,
    _queue,
    archive_paths,
    build_command,
    mark_candidate,
    publish,
    read_index,
    review_removals,
    rewrite,
    setup_removals,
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


def test_legacy_prerelease_preserves_official_path(destination: Path) -> None:
    doc, archives = make_doc("express", {"3.0.0-rc4": b"release"})
    dist = doc["versions"]["3.0.0-rc4"]["dist"]
    url = dist["tarball"].replace("-rc4", "rc4")
    dist["tarball"] = url
    client = ArchiveClient({url: next(iter(archives.values()))})
    with Store(destination) as store:
        asyncio.run(publish(store, client, "express", doc, "https://mirror.test/npm/"))
        asyncio.run(rewrite(store, client, "express", "https://new.test/npm/"))
        local = read_index(store, "express")
        assert archive_paths(local) == {"express/-/express-3.0.0rc4.tgz"}
        assert local["versions"]["3.0.0-rc4"]["dist"]["tarball"] == "https://new.test/npm/express/-/express-3.0.0rc4.tgz"
        assert (destination / "express/-/express-3.0.0rc4.tgz").read_bytes() == b"release"


def test_legacy_archive_rejects_aliases_and_foreign_paths() -> None:
    doc, _ = make_doc("pkg", {"1.0.0-rc": b"one", "1.0.0rc": b"two"})
    dist = doc["versions"]["1.0.0-rc"]["dist"]
    for path in ("pkg/-/pkg-1.0.0rc.tgz", "other/-/pkg-1.0.0rc.tgz", "pkg/-/pkg-1.0.0rc2.tgz"):
        dist["tarball"] = REGISTRY + "/" + path
        with pytest.raises(ValueError):
            archive_paths(doc, official=True)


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


# Withdrawal and retention


@pytest.fixture
def store(destination: Path) -> Iterator[Store]:
    """Use a provisioned, exclusively locked store for every withdrawal test."""
    with Store(destination) as state:
        state.run_id = "run-1"
        state.set("doc_count", 2000)
        state.set("catalog_complete", True)
        state.set("catchup_complete", True)
        setup_removals(state)
        yield state


class WithdrawalClient:
    """Controlled current metadata and catalog responses."""

    def __init__(self, documents: dict[str, dict[str, Any] | None]) -> None:
        self.documents = documents
        self.checked = 0

    def check(self) -> None:
        """Record deadline checks."""
        self.checked += 1

    async def metadata(self, name: str) -> dict[str, Any]:
        """Return current metadata or a conclusive 404."""
        document = self.documents[name]
        if document is None:
            raise NotFound("fixture absence")
        return document

    async def lookup(self, names: list[str]) -> dict[str, str]:
        """Return catalog entries for present packages."""
        return {
            name: self.documents[name]["_rev"]
            for name in names
            if self.documents[name] is not None
        }

    async def stream(self, url: str):
        """Fail if an already verified fixture is downloaded."""
        raise AssertionError(f"unexpected download: {url}")
        yield b""


def _digest(content: bytes) -> str:
    """Build an SRI fixture digest."""
    return "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode()


def _document(name: str, versions: tuple[str, ...], prefix: str, revision: str) -> dict[str, Any]:
    """Build a complete valid packument fixture."""
    leaf = name.rsplit("/", 1)[-1]
    entries = {}
    for version in versions:
        entries[version] = {
            "name": name,
            "version": version,
            "dist": {
                "tarball": f"{prefix}{name}/-/{leaf}-{version}.tgz",
                "integrity": _digest(version.encode()),
            },
        }
    return {
        "_id": name,
        "_rev": revision,
        "name": name,
        "versions": entries,
        "dist-tags": {"latest": versions[-1]},
    }


def _publish_fixture(store: Store, name: str, versions: tuple[str, ...]) -> None:
    """Write a local index, archives, and ownership records."""
    document = _document(name, versions, "https://mirror.test/npm/", "local")
    package = store.dst.joinpath(*name.split("/"))
    archive_dir = package / "-"
    archive_dir.mkdir(parents=True)
    (package / "index.json").write_text(json.dumps(document), encoding="utf-8")
    leaf = name.rsplit("/", 1)[-1]
    for version in versions:
        relative = f"{name}/-/{leaf}-{version}.tgz"
        content = version.encode()
        (store.dst / relative).write_bytes(content)
        store.db.execute(
            "INSERT INTO archives VALUES (?, ?, ?, ?)",
            (relative, name, _digest(content), len(content)),
        )


def _policy(**overrides: Any) -> dict[str, Any]:
    """Return conservative measured fixture limits."""
    policy = {
        "enabled": False,
        "dry_run": True,
        "retention_seconds": 3600,
        "max_packages_per_set": 2,
        "max_packages_per_day": 10,
        "max_archives_per_set": 10,
        "max_archives_per_day": 20,
        "max_bytes_per_set": 1000,
        "max_bytes_per_day": 2000,
    }
    policy.update(overrides)
    return policy


def _run(coroutine: Any) -> Any:
    """Run one async removal operation without an extra test dependency."""
    return asyncio.run(coroutine)


def _withdraw_version(store: Store, client: WithdrawalClient, name: str = "pkg") -> str:
    """Confirm, dry-run, approve, and withdraw one fixture version."""
    mark_candidate(store, name)
    _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "run-2"
    dry_run = _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "run-3"
    result = _run(review_removals(
        store,
        client,
        "https://mirror.test/npm/",
        _policy(enabled=True, dry_run=False, approval=dry_run["decision_set"]),
    ))
    assert result["status"] == "withdrawn"
    return dry_run["decision_set"]


def test_unrelated_publication_retry_allows_only_verified_removal_review(store: Store) -> None:
    _publish_fixture(store, "gone", ("1.0.0",))
    invalid = {"name": "broken", "_rev": "1-current", "versions": {}}
    client = WithdrawalClient({"broken": invalid, "gone": None})
    sync = Sync(store, client, "https://mirror.test/npm/", 2)
    _run(sync._batch([("broken", "1-current"), ("gone", None)], 0))
    _run(sync._review(_policy()))
    assert sync.decision["status"] == "confirming"
    store.run_id = "second"
    _run(sync._review(_policy()))
    assert sync.decision["status"] == "dry-run" and sync.decision["packages"] == 1
    assert store.db.execute("SELECT count(*) FROM retry").fetchone() == (2,)
    store.set("freeze", True)
    _run(sync._review(_policy()))
    assert sync.decision["status"] == "frozen"
    store.set("freeze", False)
    store.set("catchup_complete", False)
    _run(sync._review(_policy()))
    assert sync.decision["status"] == "incomplete"
    store.set("catchup_complete", True)
    mark_candidate(store, "broken")
    _run(sync._review(_policy()))
    assert sync.decision["status"] == "incomplete"
    assert (store.dst / "gone/index.json").is_file()


def test_old_retry_rows_block_review_until_reclassified(destination: Path) -> None:
    with Store(destination) as store:
        store.db.execute("DROP TABLE retry")
        store.db.executescript("""
            PRAGMA user_version=1;
            CREATE TABLE retry(name TEXT PRIMARY KEY, reason TEXT, attempts INTEGER, due REAL, first REAL);
            CREATE INDEX due ON retry(due,name);
            CREATE INDEX oldest ON retry(first);
            INSERT INTO retry VALUES ('old', 'failure', 1, 0, 0);
        """)
    with Store(destination) as store:
        sync = Sync(store, Fixture([]), "https://host/", 1)
        assert store.db.execute("PRAGMA user_version").fetchone() == (2,)
        assert store.db.execute("SELECT kind FROM retry").fetchone() == ("unknown",)
        _run(sync._review(_policy()))
        assert sync.decision["status"] == "incomplete"
        _run(sync._package("old", "1-current"))
        assert store.db.execute("SELECT kind FROM retry").fetchone() == ("unknown",)


def test_review_requires_two_distinct_invocations_and_exact_approval(store: Store) -> None:
    """A fixed set is reviewed twice and only its exact identity authorizes withdrawal."""
    _publish_fixture(store, "pkg", ("1.0.0", "2.0.0"))
    current = _document("pkg", ("2.0.0",), "https://registry.npmjs.org/", "2-current")
    client = WithdrawalClient({"pkg": current})
    mark_candidate(store, "pkg")

    first = _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    same_run = _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    assert first["status"] == same_run["status"] == "confirming"
    assert (store.dst / "pkg/index.json").exists()

    store.run_id = "run-2"
    dry_run = _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    assert dry_run == {
        "status": "dry-run",
        "decision_set": dry_run["decision_set"],
        "packages": 1,
        "archives": 1,
        "bytes": len(b"1.0.0"),
        "cleaned": 0,
    }
    store.run_id = "run-3"
    pending = _run(review_removals(
        store, client, "https://mirror.test/npm/", _policy(enabled=True, dry_run=False)
    ))
    assert pending["status"] == "approval-required"
    assert json.loads((store.dst / "pkg/index.json").read_text())["versions"].keys() == {
        "1.0.0", "2.0.0"
    }

    changed_policy = _run(review_removals(
        store,
        client,
        "https://mirror.test/npm/",
        _policy(
            enabled=True,
            dry_run=False,
            approval=dry_run["decision_set"],
            retention_seconds=7200,
        ),
    ))
    assert changed_policy["status"] == "approval-required"

    store.run_id = "run-4"
    approved = _run(review_removals(
        store,
        client,
        "https://mirror.test/npm/",
        _policy(enabled=True, dry_run=False, approval=dry_run["decision_set"]),
    ))
    assert approved["status"] == "withdrawn"
    assert store.db.execute(
        "SELECT status FROM removal_sets WHERE record_id = ?",
        (f"dry:{dry_run['decision_set']}",),
    ).fetchone()[0] == "consumed"
    assert set(json.loads((store.dst / "pkg/index.json").read_text())["versions"]) == {"2.0.0"}
    assert (store.dst / "pkg/-/pkg-1.0.0.tgz").exists()

    store.db.execute("UPDATE removal_candidates SET cleanup_after = 0")
    store.run_id = "run-5"
    dry_cleanup = _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    assert dry_cleanup["cleaned"] == 0
    assert (store.dst / "pkg/-/pkg-1.0.0.tgz").exists()
    store.run_id = "run-6"
    cleaned = _run(review_removals(
        store, client, "https://mirror.test/npm/", _policy(enabled=True, dry_run=False)
    ))
    assert cleaned["cleaned"] == 1
    assert not (store.dst / "pkg/-/pkg-1.0.0.tgz").exists()
    assert store.db.execute("SELECT * FROM removal_candidates").fetchall() == []


@pytest.mark.parametrize("whole_package", [False, True])
def test_interrupted_withdrawal_renews_full_retention(store: Store, whole_package: bool) -> None:
    _publish_fixture(store, "pkg", ("1.0.0", "2.0.0"))
    current = None if whole_package else _document("pkg", ("2.0.0",), REGISTRY + "/", "2-current")
    client = WithdrawalClient({"pkg": current})
    operation = "mirror.sync.npm.os.rename" if whole_package else "mirror.sync.npm.publish"
    with patch(operation, side_effect=OSError("crash")):
        with pytest.raises(OSError, match="crash"):
            _withdraw_version(store, client)
    archive = store.dst / "pkg/-/pkg-1.0.0.tgz"
    assert "1.0.0" in read_index(store, "pkg")["versions"]
    store.run_id = "recovery"
    restart = time.time() + 7200
    policy = _policy(enabled=True, dry_run=False, retention_seconds=1)
    with patch("time.time", return_value=restart):
        result = _run(review_removals(store, client, "https://mirror.test/npm/", policy))
    assert result["cleaned"] == 0 and archive.exists()
    assert store.db.execute("SELECT withdrawn_at, cleanup_after FROM removal_candidates").fetchone() == (
        restart, restart + 3600
    )
    with patch("time.time", return_value=restart + 3601):
        assert _run(review_removals(store, client, "https://mirror.test/npm/", policy))["cleaned"] == 1
    assert not archive.exists()


def test_interrupted_version_withdrawal_reconciles_published_index(store: Store) -> None:
    """A crash after index publication resumes without withdrawing more content."""
    _publish_fixture(store, "pkg", ("1.0.0", "2.0.0"))
    current = _document("pkg", ("2.0.0",), "https://registry.npmjs.org/", "2-current")
    client = WithdrawalClient({"pkg": current})
    _withdraw_version(store, client)
    store.db.execute("UPDATE removal_candidates SET status = 'withdrawing'")
    store.run_id = "run-4"
    result = _run(review_removals(
        store, client, "https://mirror.test/npm/", _policy(enabled=True, dry_run=False)
    ))
    assert result["status"] == "empty"
    assert store.db.execute(
        "SELECT status FROM removal_candidates WHERE name = 'pkg'"
    ).fetchone()[0] == "withdrawn"
    assert set(json.loads((store.dst / "pkg/index.json").read_text())["versions"]) == {"2.0.0"}


def test_reappearing_version_is_restored_without_unrelated_withdrawal(store: Store) -> None:
    """Reappearance republishes current upstream metadata with normal withdrawal guards."""
    _publish_fixture(store, "pkg", ("1.0.0", "2.0.0"))
    current = _document("pkg", ("2.0.0",), "https://registry.npmjs.org/", "2-current")
    client = WithdrawalClient({"pkg": current})
    _withdraw_version(store, client)
    store.db.execute("UPDATE removal_candidates SET cleanup_after = 0")
    client.documents["pkg"] = _document(
        "pkg", ("1.0.0", "2.0.0"), "https://registry.npmjs.org/", "3-restored"
    )
    store.run_id = "run-4"
    result = _run(review_removals(
        store, client, "https://mirror.test/npm/", _policy(enabled=True, dry_run=False)
    ))
    assert result["status"] == "empty"
    assert set(json.loads((store.dst / "pkg/index.json").read_text())["versions"]) == {
        "1.0.0", "2.0.0"
    }
    assert (store.dst / "pkg/-/pkg-1.0.0.tgz").is_file()
    assert store.db.execute("SELECT * FROM removal_candidates").fetchall() == []


def test_cleanup_rehashes_archive_before_unlink(store: Store) -> None:
    """A retained archive with changed bytes blocks physical cleanup."""
    _publish_fixture(store, "pkg", ("1.0.0", "2.0.0"))
    current = _document("pkg", ("2.0.0",), "https://registry.npmjs.org/", "2-current")
    client = WithdrawalClient({"pkg": current})
    _withdraw_version(store, client)
    archive = store.dst / "pkg/-/pkg-1.0.0.tgz"
    archive.write_bytes(b"x.0.0")
    store.db.execute("UPDATE removal_candidates SET cleanup_after = 0")
    store.run_id = "run-4"
    with pytest.raises(ValueError, match="archive digest changed"):
        _run(review_removals(
            store, client, "https://mirror.test/npm/", _policy(enabled=True, dry_run=False)
        ))
    assert archive.is_file()
    assert store.db.execute(
        "SELECT status FROM removal_candidates WHERE name = 'pkg'"
    ).fetchone()[0] == "withdrawn"


def test_missing_package_moves_index_before_retained_archive_cleanup(store: Store) -> None:
    """Whole-package removal atomically withdraws its index before its bytes."""
    _publish_fixture(store, "gone", ("1.0.0",))
    client = WithdrawalClient({"gone": None})
    mark_candidate(store, "gone")
    _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "run-2"
    dry_run = _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "run-3"
    result = _run(review_removals(
        store,
        client,
        "https://mirror.test/npm/",
        _policy(enabled=True, dry_run=False, approval=dry_run["decision_set"]),
    ))
    assert result["status"] == "withdrawn"
    assert not (store.dst / "gone/index.json").exists()
    assert (store.dst / "gone/-/gone-1.0.0.tgz").exists()
    backup = store.db.execute(
        "SELECT backup FROM removal_candidates WHERE name = 'gone'"
    ).fetchone()[0]
    backup_path = store.private / "withdrawn" / backup
    assert backup_path.is_file()

    # Replay the durable intent for a crash between its database record and rename.
    os.replace(backup_path, store.dst / "gone/index.json")
    store.db.execute(
        "UPDATE removal_candidates SET status = 'withdrawing' WHERE name = 'gone'"
    )
    store.run_id = "run-4"
    resumed = _run(review_removals(
        store, client, "https://mirror.test/npm/", _policy(enabled=True, dry_run=False)
    ))
    assert resumed["status"] == "empty"
    assert not (store.dst / "gone/index.json").exists()
    assert backup_path.is_file()


def test_interrupted_package_withdrawal_cancels_after_reappearance(store: Store) -> None:
    """Recovery preserves a public index if a whole package reappears."""
    _publish_fixture(store, "gone", ("1.0.0",))
    client = WithdrawalClient({"gone": None})
    mark_candidate(store, "gone")
    _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "run-2"
    dry_run = _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "run-3"
    _run(review_removals(
        store,
        client,
        "https://mirror.test/npm/",
        _policy(enabled=True, dry_run=False, approval=dry_run["decision_set"]),
    ))
    backup = store.db.execute(
        "SELECT backup FROM removal_candidates WHERE name = 'gone'"
    ).fetchone()[0]
    os.replace(store.private / "withdrawn" / backup, store.dst / "gone/index.json")
    store.db.execute(
        "UPDATE removal_candidates SET status = 'withdrawing' WHERE name = 'gone'"
    )
    client.documents["gone"] = _document(
        "gone", ("1.0.0",), "https://registry.npmjs.org/", "2-restored"
    )
    store.run_id = "run-4"
    result = _run(review_removals(
        store, client, "https://mirror.test/npm/", _policy(enabled=True, dry_run=False)
    ))
    assert result["status"] == "empty"
    assert (store.dst / "gone/index.json").is_file()
    assert store.db.execute("SELECT * FROM removal_candidates").fetchall() == []


def test_rejected_complete_set_makes_no_public_change(store: Store) -> None:
    """Limit evaluation rejects the whole set before the first withdrawal."""
    _publish_fixture(store, "large", ("1.0.0", "2.0.0"))
    client = WithdrawalClient({"large": None})
    mark_candidate(store, "large")
    _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "run-2"
    with pytest.raises(ValueError, match="archive set limit"):
        _run(review_removals(
            store, client, "https://mirror.test/npm/", _policy(max_archives_per_set=1)
        ))
    assert (store.dst / "large/index.json").is_file()
    assert store.db.execute(
        "SELECT status FROM removal_candidates WHERE name = 'large'"
    ).fetchone()[0] == "confirmed"


def test_default_disabled_and_recovery_freeze_do_not_check_candidates(store: Store) -> None:
    """Default-off policy and recovery freeze preserve all public content."""
    _publish_fixture(store, "pkg", ("1.0.0",))
    client = WithdrawalClient({"pkg": None})
    mark_candidate(store, "pkg")
    assert _run(review_removals(store, client, "https://mirror.test/npm/", None)) == {
        "status": "disabled"
    }
    store.set("freeze", True)
    assert _run(review_removals(store, client, "https://mirror.test/npm/", _policy())) == {
        "status": "frozen",
        "reason": "state recovery or invalid cursor",
    }
    assert client.checked == 0
    assert (store.dst / "pkg/index.json").is_file()


def test_policy_requires_measured_archive_and_byte_limits(store: Store) -> None:
    """Enabling deletion without measured destructive ceilings is rejected."""
    setup_removals(store)
    incomplete = {
        "enabled": True,
        "retention_seconds": 3600,
        "max_packages_per_set": 2,
        "max_packages_per_day": 10,
    }
    client = WithdrawalClient({})
    with pytest.raises(ValueError, match="max_archives_per_set"):
        _run(review_removals(store, client, "https://mirror.test/npm/", incomplete))


@pytest.mark.parametrize("limit", [
    "max_packages_per_set", "max_packages_per_day", "max_archives_per_day",
    "max_bytes_per_set", "max_bytes_per_day",
])
def test_late_candidate_rejects_entire_set(store: Store, limit: str) -> None:
    client = WithdrawalClient({"a": None, "b": None})
    for name in client.documents:
        _publish_fixture(store, name, ("1.0.0",))
        mark_candidate(store, name)
    _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.run_id = "second"
    cap = 5 if "bytes" in limit else 1
    with pytest.raises(ValueError, match="limit exceeded"):
        _run(review_removals(store, client, "https://mirror.test/npm/", _policy(**{limit: cap})))
    for name in client.documents:
        assert (store.dst / name / "index.json").is_file()
    assert not store.db.execute("SELECT 1 FROM removal_sets").fetchone()


def test_interrupted_reservation_counts_toward_daily_limit(store: Store) -> None:
    _publish_fixture(store, "a", ("1.0.0",))
    mark_candidate(store, "a")
    client = WithdrawalClient({"a": None})
    _run(review_removals(store, client, "https://mirror.test/npm/", _policy()))
    store.db.execute(
        "INSERT INTO removal_sets VALUES('previous', 'previous', ?, 1, 1, 5, 'run-1', 'interrupted')",
        (time.time(),),
    )
    store.run_id = "second"
    with pytest.raises(ValueError, match="daily byte limit"):
        _run(review_removals(store, client, "https://mirror.test/npm/", _policy(max_bytes_per_day=9)))
    assert (store.dst / "a/index.json").exists()


def test_restoration_rechecks_final_packument_revision(store: Store) -> None:
    _publish_fixture(store, "pkg", ("1.0.0", "2.0.0"))
    current = _document("pkg", ("2.0.0",), "https://registry.npmjs.org/", "2-current")
    _withdraw_version(store, WithdrawalClient({"pkg": current}))
    store.db.execute("UPDATE removal_candidates SET cleanup_after = 0")
    store.run_id = "run-4"

    class ChangedDuringRestore(WithdrawalClient):
        calls = 0

        async def metadata(self, name: str, *, revalidate: bool = False) -> dict:
            self.calls += 1
            document = await super().metadata(name)
            return document if self.calls == 1 else dict(document, _rev="2-stale")

    restored = _document("pkg", ("1.0.0", "2.0.0"), "https://registry.npmjs.org/", "3-restored")
    with pytest.raises(ValueError, match="revisions disagree"):
        _run(review_removals(store, ChangedDuringRestore({"pkg": restored}), "https://mirror.test/npm/",
                    _policy(enabled=True, dry_run=False)))
    assert json.loads((store.dst / "pkg/index.json").read_text())["_rev"] == "2-current"
    assert (store.dst / "pkg/-/pkg-1.0.0.tgz").exists()


# Catalog and change feeds


def catalog(*names: str) -> dict:
    return {"rows": [{"id": n, "key": n, "value": {"rev": "1-test"}} for n in names]}


class Fixture:
    def __init__(self, pages: list) -> None:
        self.pages = iter(pages)
        self.names = []

    def check(self) -> None:
        pass

    async def catalog(self, path: str = "") -> dict:
        page = next(self.pages)
        if isinstance(page, Exception):
            raise page
        return page

    async def metadata(self, name: str, *, revalidate: bool = False) -> dict:
        self.names.append(name)
        return {"_rev": "0-stale"}


def test_disappearing_boundary_and_restart(destination):
    info = {"doc_count": 3, "update_seq": 23}
    client = Fixture([info, catalog("a"), Pause()])
    with Store(destination) as store:
        with pytest.raises(Pause):
            asyncio.run(Sync(store, client, "https://host/", 2).bootstrap())
        assert store.get("key") == "a"
    client = Fixture([catalog("b", "c"), catalog("c"), dict(info, update_seq=29)])
    with Store(destination) as store:
        asyncio.run(Sync(store, client, "https://host/", 2).bootstrap())
        assert sorted(client.names) == ["b", "b", "c", "c"]
        assert store.get("cursor") == 23 and store.get("target") == 29
        assert store.db.execute("SELECT count(*) FROM retry").fetchone()[0] == 3
        assert not store.db.execute("SELECT 1 FROM packages WHERE revision IS NOT NULL").fetchone()


@pytest.mark.parametrize("page", [catalog("a"), catalog("b", "b"), catalog("d", "c"), {"rows": [{}]}])
def test_bad_page(page):
    with pytest.raises(ValueError):
        _catalog_rows(page, "b")


def event(seq: int, name: str) -> dict:
    return {"id": name, "seq": seq, "changes": [{"rev": "1-test"}]}


@pytest.mark.parametrize("feed", [False, True])
def test_deadline_queues_unfinished_packages_before_checkpoint(destination: Path, feed: bool) -> None:
    page = {"results": [event(2, "slow"), event(3, "z")], "last_seq": 3}

    class BudgetClient(Fixture):
        async def metadata(self, name: str) -> dict:
            if name == "slow":
                raise npm.DeadlineReached("budget exhausted")
            await asyncio.sleep(0)
            doc, _ = make_doc(name, {"1.0.0": b"ok"})
            return dict(doc, _rev="1-test")

        async def stream(self, url: str):
            yield b"ok"

    with Store(destination) as store:
        client = BudgetClient([page] if feed else [catalog("slow", "z"), Pause()])
        sync = Sync(store, client, "https://host/", 2)
        if feed:
            store.set("cursor", 1)
            store.set("target", 3)
            asyncio.run(sync._feed())
        else:
            with pytest.raises(Pause):
                asyncio.run(sync.enumerate(1))
    with Store(destination) as store:
        assert (store.get("cursor") == 3 if feed else store.get("key") == "z")
        assert store.db.execute("SELECT name FROM retry").fetchall() == [("slow",)]
        assert read_index(store, "z")["_rev"] == "1-test"
        assert read_index(store, "slow") is None


def test_rate_limit_replays_unfinished_batch(destination: Path) -> None:
    class Limited(Fixture):
        async def metadata(self, name: str) -> dict:
            raise Pause("HTTP 429")

    with Store(destination) as store:
        with pytest.raises(Pause):
            asyncio.run(Sync(store, Limited([catalog("pkg")]), "https://host/", 1).enumerate(1))
        assert not store.get("key")
        assert not store.db.execute("SELECT name FROM retry").fetchall()
    with Store(destination) as store:
        client = Fixture([catalog("pkg"), catalog("pkg")])
        asyncio.run(Sync(store, client, "https://host/", 1).enumerate(1))
        assert store.get("key") == "pkg"
        assert store.db.execute("SELECT name FROM retry").fetchall() == [("pkg",)]


def test_partial_feed_duplicate_and_crossing(destination):
    page = {"results": [event(2, "a"), event(4, "a"), event(7, "b")], "last_seq": 7}
    client = Fixture([page])

    async def interrupted(name: str, *, revalidate: bool = False) -> dict:
        if name == "b":
            raise Pause()
        client.names.append(name)
        return {"_rev": "stale"}

    client.metadata = interrupted
    with Store(destination) as store:
        store.set("cursor", 1)
        store.set("target", 5)
        with pytest.raises(Pause):
            asyncio.run(Sync(store, client, "https://host/", 2)._feed())
        assert client.names == ["a", "a"]
        assert store.get("cursor") == 4 and store.get("target") == 5
    with Store(destination) as store:
        client = Fixture([{"results": [event(7, "b")], "last_seq": 7}])
        asyncio.run(Sync(store, client, "https://host/", 2)._feed())
        assert store.get("cursor") == 7 and store.get("target") is None
        assert store.db.execute("SELECT count(*) FROM retry").fetchone()[0] == 2


def test_empty_feed_requires_proof(destination):
    with Store(destination) as store:
        store.set("cursor", 1)
        store.set("target", 5)
        for last in (1, 10, "5"):
            client = Fixture([{"results": [], "last_seq": last}, {"update_seq": 6, "doc_count": 2}])
            with pytest.raises(ValueError):
                asyncio.run(Sync(store, client, "https://host/", 2)._feed())
            assert store.get("cursor") == 1
        client = Fixture([{"results": [], "last_seq": 5}, {"update_seq": 6, "doc_count": 2}])
        asyncio.run(Sync(store, client, "https://host/", 2)._feed())
        assert store.get("cursor") == 5


def test_large_backlog_and_invalid_cursor(destination):
    with Store(destination) as store:
        with store.db:
            store.db.execute("BEGIN")
            for i in range(1030):
                _queue(store, f"pkg-{i}", "temporary failure")
        store.set("cursor", 50)
        store.set("enumerated", True)
    with Store(destination) as store:
        assert store.db.execute("SELECT count(*) FROM retry").fetchone()[0] == 1030
        client = Fixture([{"doc_count": 3, "update_seq": 3}])
        client.deadline = time.monotonic() + 120
        with pytest.raises(InvalidCursor):
            asyncio.run(Sync(store, client, "https://host/", 2).synchronize())
        assert store.get("freeze") and store.get("cursor") is None


def test_rewrite_supersedes_previous_prefix_without_network(destination):
    with Store(destination) as store:
        old = "https://old.test/npm/"
        store.set("prefix", old)
        store.set("cursor", 123)
        for name in ("a", "b"):
            doc, archives = make_doc(name, {"1.0.0": b"example"})
            asyncio.run(publish(store, ArchiveClient(archives), name, doc, old))
            store.db.execute("INSERT INTO packages(name) VALUES(?)", (name,))
        store.set("prefix", "https://intermediate.test/")
        store.set("rewrite", "a")
        new = "https://new.test/node/"
        asyncio.run(Sync(store, Fixture([]), new, 2).synchronize())
        for name in ("a", "b"):
            doc = read_index(store, name)
            assert doc["versions"]["1.0.0"]["dist"]["tarball"].startswith(new)
        assert store.get("cursor") == 123 and store.get("rewrite") is None


@pytest.mark.parametrize("scoped", [False, True])
def test_inventory_resumes_across_buffers_and_reopens(destination: Path, scoped: bool) -> None:
    prefix = "@team/" if scoped else ""
    expected = {f"{prefix}pkg-{i}" for i in range(1301)}
    with Store(destination) as store:
        store.set("inventory", True)
        for name in expected:
            (destination / name).mkdir(parents=True)

    class Limited(Fixture):
        remaining = 149

        def check(self) -> None:
            self.remaining -= 1
            if self.remaining < 0:
                raise Pause()

    for _ in range(12):
        with Store(destination) as store:
            try:
                Sync(store, Limited([]), "https://host/", 1)._inventory()
            except Pause:
                assert store.get("inventory_cursor")
                continue
            assert not store.get("inventory_cursor")
            assert {row[0] for row in store.db.execute("SELECT name FROM packages")} == expected
            return
    pytest.fail("inventory failed to advance")


def test_inventory_restarts_changed_directory(destination: Path) -> None:
    with Store(destination) as store:
        for name in ("one", "two", "three"):
            (destination / name).mkdir()
        sync = Sync(store, Fixture([]), "https://host/", 1)
        with patch.object(sync.client, "check", side_effect=[None, Pause()]), pytest.raises(Pause):
            sync._inventory()
        anchor = store.get("inventory_cursor")[0][2]
        (destination / anchor).rename(destination / "replacement")
        sync._inventory()
        assert store.db.execute("SELECT name FROM packages WHERE name='replacement'").fetchone()


def test_old_bootstrap_uses_previous_catchup_for_first_scan(destination: Path) -> None:
    with Store(destination) as store:
        for key, value in {"enumerated": True, "generation": 1, "cursor": 1,
                           "catalog_complete": True, "last_feed": 123, "last_scan": 0}.items():
            store.set(key, value)
        _run(Sync(store, Fixture([]), "https://host/", 1).bootstrap())
        assert store.get("last_scan") == 123


def test_first_rolling_scan_waits_for_interval_after_initial_catchup(destination: Path) -> None:
    info = {"doc_count": 1, "update_seq": 3}

    class Registry(Fixture):
        async def metadata(self, name: str) -> dict:
            doc, _ = make_doc(name, {"1.0.0": b"ok"})
            return dict(doc, _rev="1-test")

        async def stream(self, url: str):
            yield b"ok"

    client = Registry([dict(info, update_seq=2), catalog("pkg"), catalog("pkg"), info, Pause()])
    client.deadline = time.monotonic() + 120
    with Store(destination) as store:
        with pytest.raises(Pause):
            _run(Sync(store, client, "https://host/", 1).synchronize(60))
        assert not store.get("last_scan") and not store.get("catalog_complete")
    client = Registry([{"results": [], "last_seq": 3}, info, info, info, catalog("pkg"), catalog("pkg"), info])
    client.deadline = time.monotonic() + 120
    with Store(destination) as store, patch("time.time", return_value=1000):
        _run(Sync(store, client, "https://host/", 1).synchronize(60))
        assert store.get("last_scan") == 1000
    with Store(destination) as store:
        with patch("time.time", return_value=1059):
            _run(Sync(store, client, "https://host/", 1).synchronize(60))
        assert not store.get("scanning")
        with patch("time.time", return_value=1060):
            _run(Sync(store, client, "https://host/", 1).synchronize(60))
        assert store.get("scanning") == 2 and store.get("scan_end")


def test_scan_reconciles_local_only_after_catchup(destination):
    with Store(destination) as store:
        store.set("generation", 1)
        store.set("cursor", 5)
        (destination / "@scope/lost").mkdir(parents=True)
        client = Fixture([catalog("a"), catalog("a"), {"doc_count": 1, "update_seq": 6}])
        lookups = []

        async def lookup(names: list[str]) -> dict:
            lookups.append(names)
            return {}

        client.lookup = lookup
        sync = Sync(store, client, "https://host/", 1)
        asyncio.run(sync._scan(60))
        assert store.get("scan_end") and store.get("scan_target") == 6 and not lookups
        store.set("catchup_complete", True)
        asyncio.run(sync._scan(60))
        assert not lookups
        store.set("cursor", 6)
        asyncio.run(sync._scan(60))
        assert lookups == [["@scope/lost"]]
        assert store.get("generation") == 2


def test_archive_404_is_not_a_withdrawal(destination):
    class MissingArchive(Fixture):
        async def metadata(self, name: str) -> dict:
            doc, _ = make_doc(name, {"1.0.0": b"bytes"})
            return dict(doc, _rev="1-test")

        async def stream(self, url: str):
            raise NotFound("HTTP 404")
            yield

    with Store(destination) as store:
        sync = Sync(store, MissingArchive([]), "https://host/", 1)
        asyncio.run(sync._batch([("a", "1-test")], 1))
        assert store.db.execute("SELECT name FROM retry").fetchall() == [("a",)]
        assert not store.db.execute("SELECT name FROM removal_candidates").fetchall()


@pytest.mark.parametrize("rev", [None, "1-older", "2-wrong", "2-current"])
def test_metadata_revalidates_only_unproven_revisions(destination, rev):
    name = "@scope/pkg"
    doc, archives = make_doc(name, {"1.0.0": b"verified"})
    url = "https://registry.npmjs.org/@scope%2Fpkg"
    requests = []

    class Registry:
        @asynccontextmanager
        async def request(self, method, target, **kwargs):
            assert method == "GET" and not kwargs["allow_redirects"]
            requests.append(target)
            if target == url:
                body = dict(doc, _rev=rev) if rev else doc
            elif target == url + "?write=true":
                body = dict(doc, _rev="2-current", description="revalidated")
            else:
                yield Response(200, archives[target])
                return
            yield Response(200, json.dumps(body).encode())

    with Store(destination) as store:
        client = npm.Client(store, Registry(), time.monotonic() + 10)
        asyncio.run(Sync(store, client, "https://host/", 1)._batch([(name, "2-current")], 1))
        refreshed = rev != "2-current"
        assert requests == [url] + ([url + "?write=true"] if refreshed else []) + list(archives)
        assert read_index(store, name).get("description") == ("revalidated" if refreshed else None)
        assert store.db.execute("SELECT revision FROM packages").fetchone() == ("2-current",)
        assert not store.db.execute("SELECT name FROM retry").fetchall()


def test_withdrawal_rechecks_catalog_after_revalidation():
    class Registry(WithdrawalClient):
        checks = 0

        async def metadata(self, name, *, revalidate=False):
            return {"name": name, "_rev": "2-current" if revalidate else "1-old"}

        async def lookup(self, names):
            self.checks += 1
            return {"pkg": "2-current" if self.checks == 1 else "3-newer"}

    with pytest.raises(ValueError, match="revisions disagree"):
        _run(npm._current_metadata(Registry({}), "pkg"))


@pytest.mark.parametrize("rev", [None, "1-older", "404"])
def test_unproven_metadata_never_replaces_published_package(destination, rev):
    original, responses = make_doc("pkg", {"1.0.0": b"original"})
    original["_rev"] = "1-original"

    class Unproven(Fixture):
        async def metadata(self, name: str, *, revalidate: bool = False) -> dict:
            if revalidate and rev == "404":
                raise NotFound("HTTP 404")
            doc, _ = make_doc(name, {"1.0.0": b"original", "2.0.0": b"new"})
            if rev is not None:
                doc["_rev"] = rev
            return doc

    with Store(destination) as store:
        asyncio.run(publish(store, ArchiveClient(responses), "pkg", original, "https://host/"))
        store.db.execute("INSERT INTO packages(name, revision) VALUES ('pkg', '1-original')")
        sync = Sync(store, Unproven([]), "https://host/", 1)
        asyncio.run(sync._batch([("pkg", "2-current")], 1))
        assert read_index(store, "pkg")["_rev"] == "1-original"
        assert store.db.execute("SELECT observed,revision FROM packages").fetchone() == ("2-current", "1-original")
        assert store.db.execute("SELECT name FROM retry").fetchone() == ("pkg",)
        assert not store.db.execute("SELECT name FROM removal_candidates").fetchall()


# Worker delegation


def package() -> mirror.structure.Package:
    return mirror.structure.Package(
        pkgid="npm", name="npm", href="/npm/", synctype="npm", syncrate=3600, status="ACTIVE", link=[],
        settings=mirror.structure.PackageSettings(False, REGISTRY, "/srv/ftp/npm"),
    )


def test_builtin_invocation(clean_plugin_registry, monkeypatch, tmp_path):
    assert "npm" in mirror.sync.methods
    config = SimpleNamespace(hostname="mirror.test", uid=42, gid=43, max_runtime_seconds=600)
    monkeypatch.setattr(mirror, "conf", config, raising=False)
    logger = logging.Logger("npm")
    with closing(logging.FileHandler(tmp_path / "run.log")) as handler:
        logger.addHandler(handler)
        with patch("mirror.socket.worker.execute_command") as worker, patch("mirror.sync.on_sync_done") as done:
            job = package()
            execute = mirror.plugin.get_record("npm").execute
            execute(job, logger, "auto")
            args = worker.call_args.kwargs
            assert args["uid"] == 42 and args["gid"] == 43
            assert args["job_id"] == "npm" and args["log_path"] == handler.baseFilename
            assert args["commandline"][1:4] == ["-I", "-m", "mirror.sync.npm"]
            assert json.loads(args["commandline"][-1])["budget"] == 570
            done.assert_not_called()
            job.settings.src += ".attacker"
            execute(job, logger, "manual")
            done.assert_called_once_with("npm", success=False, returncode=None)
            worker.assert_called_once()


@pytest.mark.parametrize("host,href", [("a@evil", "/"), ("host", "/../"), ("host", "//"), ("host", "/%2f/")])
def test_invalid_public_prefix(host, href):
    job = package()
    job.href = href
    with pytest.raises(ValueError):
        build_command(job, host, 0)
