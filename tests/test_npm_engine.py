"""Exercise npm synchronization with real local storage and a controlled registry."""

import hashlib
import os
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from unittest.mock import Mock

import pytest

from mirror.sync import _npm_engine as engine
from mirror.sync._npm_registry import REGISTRY, Missing, Registry, RegistryError, RunLimit, Tarball
from mirror.sync._npm_state import Progress, Settings
from mirror.sync._npm_storage import Store


class _Upstream(Registry):
    """A fixed-sequence feed with independently mutable package documents."""

    def __init__(self) -> None:
        super().__init__()
        self.docs = {}
        self.archives = {}
        self.feed = []
        self.fetches = Counter()
        self.downloads = Counter()

    def publish(self, name: str = "demo", versions: tuple[str, ...] = ("1",), *, payload: bytes = b"archive") -> None:
        revision = f"{len(self.feed) + 1}-abc"
        doc = {"name": name, "_rev": revision, "versions": {}, "dist-tags": {"latest": versions[-1]}}
        for version in versions:
            path = f"{name}/-/{name.split('/')[-1]}-{version}.tgz"
            self.archives[path] = payload
            doc["versions"][version] = {
                "version": version, "dist": {
                    "tarball": f"{REGISTRY}/{path}", "shasum": hashlib.sha1(payload).hexdigest(),
                },
            }
        self.docs[name] = doc
        self.feed.append((name, revision, False))

    def withdraw(self, name: str = "demo") -> None:
        del self.docs[name]
        self.feed.append((name, f"{len(self.feed) + 1}-deleted", True))

    def status(self) -> tuple[int, int]:
        return len(self.feed), len(self.docs)

    def catalog(self, after: str, limit: int) -> tuple[list[tuple[str, str]], bool]:
        page = [(key, self.docs[key]["_rev"]) for key in sorted(self.docs) if key > after]
        return page[:limit], len(page) <= limit

    def changes(self, since: int, target: int) -> tuple[dict[str, tuple[str, bool]], int]:
        return {key: (rev, deleted) for key, rev, deleted in self.feed[since:target]}, target

    def lookup(self, names: list[str]) -> set[str]:
        return set(names) & self.docs.keys()

    def document(self, name: str) -> dict:
        self.fetches[name] += 1
        if name not in self.docs:
            raise Missing("HTTP 404")
        return deepcopy(self.docs[name])

    def download(self, archive: Tarball, output: BinaryIO) -> None:
        self.downloads[archive.path] += 1
        payload = self.archives[archive.path]
        if hashlib.sha1(payload).digest() != archive.digest:
            raise RegistryError("Corrupt download")
        output.write(payload)


class _Harness:
    def __init__(self, settings: Settings, store: Store, pool: ThreadPoolExecutor) -> None:
        self.settings = settings
        self.store = store
        self.pool = pool
        self.remote = _Upstream()
        self.saved = []
        self.clock = 10_000
        self.index = settings.dst / "demo/index.json"
        self.archive = settings.dst / "demo/-/demo-1.tgz"

    def worker(self, save: Callable[[dict], None] | None = None) -> engine._Mirror:
        state = Progress.start(self.settings, self.saved[-1] if self.saved else None)
        return engine._Mirror(self.settings, self.store, self.remote, self.pool, state, save or self.saved.append)

    def sync(self) -> None:
        self.worker().sync(3600)

    def maintain(self, mode: str) -> None:
        worker = self.worker()
        worker.save = None
        worker.maintain(mode)


class _CheckpointHarness:
    """Model acknowledged state while exercising the top-level worker entry point."""

    def __init__(self, settings: Settings) -> None:
        self.saved = [asdict(Progress.start(settings, None))]
        self.paths: list[Path] = []

    def client(self, path: Path) -> "_CheckpointHarness":
        self.paths.append(path)
        return self

    def __enter__(self) -> "_CheckpointHarness":
        self.state = deepcopy(self.saved[-1])
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def save(self, state: dict) -> None:
        persisted = deepcopy(state)
        persisted["batch"] = self.saved[-1]["batch"] + 1
        self.saved.append(persisted)


@pytest.fixture
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    settings = Settings.parse(REGISTRY, str(tmp_path / "npm"), "mirror.test", "/npm", {"scan_interval": "PT1H"})
    with Store(settings.dst) as store, ThreadPoolExecutor(max_workers=2) as pool:
        harness = _Harness(settings, store, pool)
        monkeypatch.setattr(engine, "time", SimpleNamespace(time=lambda: harness.clock))
        yield harness


def test_initial_enumeration_catches_concurrent_changes_and_defers_withdrawal(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    job.remote.publish("@test/dep")
    status = job.remote.status

    def advance_on_second_status() -> tuple[int, int]:
        if job.remote.status.call_count == 2:
            assert job.index.exists()
            job.remote.withdraw()
            job.remote.publish("@test/dep", ("1", "2"))
        return status()

    def save(state: dict) -> None:
        if state["phase"] != "incremental":
            assert not state["pending"]
            if state["phase"] == "catchup":
                assert job.index.exists()
        job.saved.append(state)

    monkeypatch.setattr(job.remote, "status", Mock(side_effect=advance_on_second_status))
    job.worker(save).sync(3600)
    assert job.saved[0]["initial_seq"] == 2
    assert job.saved[-1]["last_seq"] == 4
    assert job.saved[-1]["phase"] == "incremental"
    assert not job.saved[-1]["retry"]
    assert not job.index.exists() and not job.archive.exists()
    assert (job.settings.dst / "@test/dep/-/dep-2.tgz").read_bytes() == b"archive"
    assert job.remote.downloads["@test/dep/-/dep-1.tgz"] == 1


def test_large_catchup_replays_withdrawals_without_filling_retry_queue(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "MAX_RETRIES", 1)
    for name in ("a", "b", "c"):
        job.remote.publish(name)
    status = job.remote.status

    def withdraw_after_enumeration() -> tuple[int, int]:
        if job.remote.status.call_count == 2:
            for name in ("a", "b", "c"):
                job.remote.withdraw(name)
        return status()

    monkeypatch.setattr(job.remote, "status", Mock(side_effect=withdraw_after_enumeration))
    job.sync()
    assert any(state["revisit_seq"] == 3 for state in job.saved)
    assert job.saved[-1]["last_seq"] == 6 and not job.saved[-1]["retry"]
    assert not list(job.store.iter_packages())


def test_malformed_unpublish_marker_cannot_authorize_deletion(job: _Harness) -> None:
    job.remote.publish()
    job.sync()
    job.remote.withdraw()
    job.remote.docs["demo"] = {"name": "demo", "_rev": "2-deleted", "time": {"unpublished": True}, "versions": []}
    with pytest.raises(RuntimeError, match="awaiting retry"):
        job.sync()
    assert job.archive.exists() and job.index.exists()


def test_replay_unacknowledged_page_reuses_verified_archives(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "PAGE_SIZE", 1)
    job.remote.publish()
    job.remote.publish("later")

    def save(state: dict) -> None:
        if state["phase"] == "catchup":
            raise OSError("master rejected checkpoint")
        job.saved.append(state)

    with pytest.raises(OSError, match="master"):
        job.worker(save).sync(3600)
    assert job.saved[-1]["last_key"] == "demo"
    assert job.saved[-1]["initial_seq"] == 2
    job.sync()
    assert job.saved[-1]["copied"] == 2
    assert job.remote.fetches == {"demo": 1, "later": 2}
    assert sum(job.remote.downloads.values()) == 2


def test_change_failure_preserves_index_and_persists_independent_retry(job: _Harness) -> None:
    job.remote.publish()
    job.sync()
    before = job.index.read_bytes()
    job.remote.publish(versions=("1", "2"))
    job.remote.archives["demo/-/demo-2.tgz"] = b"bad"
    with pytest.raises(RuntimeError, match="awaiting retry"):
        job.sync()
    assert job.index.read_bytes() == before
    assert job.saved[-1]["last_seq"] == 2
    retry = job.saved[-1]["retry"]["demo"]
    assert retry["revision"] == "2-abc" and retry["due"] > job.clock
    assert not (job.settings.dst / "demo/-/demo-2.tgz").exists()
    job.remote.archives["demo/-/demo-2.tgz"] = b"archive"
    job.clock = retry["due"]
    job.sync()
    assert not job.saved[-1]["retry"]
    assert job.store.read_index("demo")["dist-tags"]["latest"] == "2"


def test_rolling_scan_repairs_missing_files_and_skips_unchanged_metadata(job: _Harness) -> None:
    job.remote.publish()
    job.sync()
    job.archive.unlink()
    job.sync()
    assert job.archive.read_bytes() == b"archive"
    assert job.remote.fetches["demo"] == 1
    assert job.saved[-1]["scan_completed"] == job.clock
    job.index.write_text("{")
    job.clock += 3600
    job.sync()
    assert job.store.read_index("demo")["name"] == "demo"
    assert job.remote.fetches["demo"] == 2


def test_catalog_ahead_of_public_metadata_allows_population_but_never_early_removal(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish(versions=("1", "2"))
    monkeypatch.setattr(job.remote, "catalog", lambda after, limit: ([("demo", "44-newer")], True))
    job.sync()
    assert job.archive.exists() and not job.saved[-1]["retry"]
    job.remote.publish(versions=("2",))
    job.remote.feed[-1] = ("demo", "44-newer", False)
    with pytest.raises(RuntimeError, match="awaiting retry"):
        job.sync()
    assert job.archive.exists() and job.saved[-1]["retry"]["demo"]["revision"] == "44-newer"
    job.remote.docs["demo"]["_rev"] = "44-newer"
    job.clock = job.saved[-1]["retry"]["demo"]["due"]
    job.sync()
    assert not job.archive.exists() and not job.saved[-1]["retry"]


def test_rolling_scan_spreads_work_and_resumes_each_cursor(job: _Harness) -> None:
    job.settings = replace(job.settings, scan_interval=6 * 3600)
    for name in ("one", "two", "three"):
        job.remote.publish(name)
    job.sync()
    local = [name for name, _, _ in job.store.iter_packages()]
    positions = []
    for _ in range(6):
        job.sync()
        positions.append((job.saved[-1]["scan_phase"], job.saved[-1]["scan_cursor"]))
        job.clock += 3600
    assert positions == [
        ("catalog", "one"), ("catalog", "three"), ("local", ""),
        ("local", local[1]), ("local", local[2]), ("catalog", ""),
    ]
    assert job.saved[-1]["scan_completed"] > job.saved[-1]["scan_started"]


def test_rewrite_prefix_ignores_completed_scan_and_reuses_archives(job: _Harness) -> None:
    job.remote.publish()
    job.sync()
    job.sync()
    assert job.saved[-1]["scan_completed"] == job.clock
    job.settings = replace(job.settings, base="https://new.test/mirror/npm/")
    job.sync()
    dist = job.store.read_index("demo")["versions"]["1"]["dist"]
    assert dist["tarball"] == "https://new.test/mirror/npm/demo/-/demo-1.tgz"
    assert job.remote.fetches["demo"] == 1
    assert job.remote.downloads["demo/-/demo-1.tgz"] == 1


def test_changed_digest_rechecks_same_size_and_preserves_deprecated_version(job: _Harness) -> None:
    job.remote.publish()
    job.sync()
    job.remote.publish(payload=b"updated")
    job.remote.docs["demo"]["versions"]["1"]["deprecated"] = "old"
    job.sync()
    assert job.archive.read_bytes() == b"updated"
    assert job.store.read_index("demo")["versions"]["1"]["deprecated"] == "old"


@pytest.mark.parametrize("broken", ["2", "3"])
def test_failed_download_keeps_every_previously_referenced_digest(job: _Harness, broken: str) -> None:
    job.remote.publish(versions=("1", "2"))
    job.sync()
    original = job.index.read_bytes()
    job.remote.publish(versions=("1", "2", "3"), payload=b"changed")
    job.remote.archives[f"demo/-/demo-{broken}.tgz"] = b"invalid"
    with pytest.raises(RuntimeError, match="awaiting retry"):
        job.sync()
    assert job.index.read_bytes() == original
    assert job.archive.read_bytes() == b"archive"
    assert (job.archive.parent / "demo-2.tgz").read_bytes() == b"archive"
    assert not list((job.store.private / "staging").iterdir())


def test_withdrawal_cleans_managed_tarballs_without_a_usable_index_or_xattrs(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    job.sync()
    job.index.write_text("{")
    other = job.archive.parent / "other.tgz"
    other.write_bytes(b"unrelated")
    monkeypatch.setattr(job.store, "has_recorded_size", lambda _: False)
    job.remote.withdraw()
    job.sync()
    assert not job.index.exists() and not job.archive.exists()
    assert other.read_bytes() == b"unrelated"


def test_index_write_failure_rolls_back_replaced_archives(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish(versions=("1", "2"))
    job.sync()
    original = job.index.read_bytes()
    job.remote.publish(versions=("1", "2"), payload=b"changed")
    monkeypatch.setattr(job.store, "publish_index", Mock(side_effect=OSError("no space left")))
    with pytest.raises(OSError, match="no space left"):
        job.sync()
    assert job.index.read_bytes() == original
    assert job.archive.read_bytes() == b"archive"
    assert (job.archive.parent / "demo-2.tgz").read_bytes() == b"archive"
    assert not list((job.store.private / "staging").iterdir())


def test_manual_passes_hash_and_refetch_without_advancing_or_deleting(job: _Harness) -> None:
    job.remote.publish(versions=("1", "2"))
    job.sync()
    before = deepcopy(job.saved)
    job.archive.write_bytes(b"damaged")
    job.maintain("verify")
    assert job.archive.read_bytes() == b"archive"
    assert job.remote.fetches["demo"] == 1
    index = job.store.read_index("demo")
    del index["versions"]["1"]
    job.store.publish_index("demo", index)
    job.maintain("refresh")
    assert set(job.store.read_index("demo")["versions"]) == {"1", "2"}
    job.remote.publish(versions=("2",))
    job.maintain("refresh")
    assert job.archive.exists()
    assert job.saved == before


def test_routine_scan_checks_size_without_hashing_every_file(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    job.sync()
    with monkeypatch.context() as patch:
        patch.setattr(Tarball, "matches", Mock(side_effect=AssertionError("unexpected digest pass")))
        job.sync()
    if not job.store.has_recorded_size("demo/-/demo-1.tgz"):
        pytest.skip("No user xattr support on this filesystem")
    job.archive.write_bytes(b"short")
    job.clock += 3600
    job.sync()
    assert job.archive.read_bytes() == b"archive"
    os.removexattr(job.archive, "user.mirror.size")
    job.clock += 3600
    job.sync()
    assert os.getxattr(job.archive, "user.mirror.size") == b"7"
    assert job.remote.downloads["demo/-/demo-1.tgz"] == 2


def test_pending_removal_persisted_before_mutation_then_revalidated_on_replay(job: _Harness) -> None:
    job.remote.publish(versions=("1", "2"))
    job.sync()
    job.remote.publish(versions=("2",))

    def save(state: dict) -> None:
        job.saved.append(state)
        if state["pending"]:
            assert job.archive.exists()
            assert "1" in job.store.read_index("demo")["versions"]
            raise OSError("worker died after save")

    with pytest.raises(OSError, match="worker died"):
        job.worker(save).sync(3600)
    assert job.saved[-1]["last_seq"] == 1
    assert job.saved[-1]["pending"]["demo"]["paths"] == ["demo-1.tgz"]
    job.remote.publish(versions=("1", "2"))
    job.sync()
    assert job.archive.exists() and not job.saved[-1]["pending"]
    assert job.store.read_index("demo")["_rev"] == "3-abc"


def test_pending_removal_replay_after_partial_unlink_is_idempotent(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    job.sync()
    job.remote.withdraw()
    remove = job.store.remove

    def fail_after_index(path: str) -> None:
        if path.endswith(".tgz"):
            assert not job.index.exists()
            raise PermissionError("denied")
        remove(path)

    with monkeypatch.context() as patch:
        patch.setattr(job.store, "remove", fail_after_index)
        with pytest.raises(PermissionError):
            job.sync()
    assert job.saved[-1]["pending"]
    assert job.archive.exists()
    job.sync()
    assert not job.archive.exists()
    assert not job.saved[-1]["pending"]
    assert job.saved[-1]["last_seq"] == 2


def test_missed_withdrawal_needs_separate_runs_and_survives_failed_confirmation(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    job.sync()
    del job.remote.docs["demo"]
    job.sync()
    assert job.index.exists() and job.archive.exists()
    assert job.saved[-1]["retry"]["demo"]["observed"]
    with monkeypatch.context() as patch:
        patch.setattr(job.remote, "lookup", Mock(side_effect=RegistryError("HTTP 503")))
        with pytest.raises(RuntimeError, match="awaiting retry"):
            job.sync()
    retry = job.saved[-1]["retry"]["demo"]
    assert retry["local_only"] and retry["observed"] and job.index.exists()
    job.clock = retry["due"]
    job.sync()
    assert not job.index.exists() and not job.archive.exists()
    assert not job.saved[-1]["retry"]


def test_reappearing_package_and_transient_404_preserve_local_files(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    job.sync()
    original = job.remote.docs.pop("demo")
    job.sync()
    job.remote.docs["demo"] = original
    job.sync()
    assert job.index.exists() and job.archive.exists()
    assert not job.saved[-1]["retry"]
    job.remote.publish()
    with monkeypatch.context() as patch:
        patch.setattr(job.remote, "document", Mock(side_effect=Missing("temporary")))
        with pytest.raises(RuntimeError, match="awaiting retry"):
            job.sync()
    assert job.index.exists() and job.archive.exists()


def test_abnormal_deletion_count_preserves_cursor_files_and_index(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    job.sync()
    job.remote.withdraw()
    monkeypatch.setattr(engine, "MAX_DELETIONS", 1)
    with pytest.raises(RuntimeError, match="Refusing 2 npm deletions"):
        job.sync()
    assert job.saved[-1]["last_seq"] == 1 and not job.saved[-1]["pending"]
    assert job.saved[-1]["blocked_deletions"] == 2
    with pytest.raises(RuntimeError, match="Operator review"):
        job.sync()
    assert job.index.exists() and job.archive.exists()


def test_retry_queue_overflow_keeps_previous_committed_position(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish("one")
    job.remote.publish("two")
    monkeypatch.setattr(engine, "MAX_RETRIES", 1)
    monkeypatch.setattr(job.remote, "document", Mock(side_effect=RegistryError("HTTP 503")))
    with pytest.raises(RuntimeError, match="retry queue full"):
        job.sync()
    assert job.saved[-1]["last_key"] == ""
    assert not job.saved[-1]["retry"]


def test_run_limit_does_not_advance_partial_page(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    with monkeypatch.context() as patch:
        patch.setattr(job.remote, "download", Mock(side_effect=RunLimit))
        with pytest.raises(RunLimit):
            job.sync()
    assert job.saved[-1]["initial_seq"] == 1 and job.saved[-1]["last_key"] == ""
    assert not job.index.exists()
    job.sync()
    assert job.index.exists()


def test_top_level_run_replays_a_budget_limited_partial_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings.parse(
        REGISTRY,
        str(tmp_path / "npm"),
        "mirror.test",
        "/npm",
        {"concurrency": 1, "scan_interval": "PT1H"},
    )
    remote = _Upstream()
    remote.publish("a")
    remote.publish("b")
    checkpoint = _CheckpointHarness(settings)
    download = remote.download

    def stop_on_second_package(archive: Tarball, output: BinaryIO) -> None:
        if archive.path.startswith("b/"):
            raise RunLimit
        download(archive, output)

    monkeypatch.setattr(engine, "CheckpointClient", checkpoint.client)
    monkeypatch.setattr(engine, "Registry", lambda *args: remote)
    monkeypatch.setattr(remote, "download", stop_on_second_package)

    run_dir = tmp_path / "run"
    engine.run(settings, 3600, 0, "sync", run_dir)
    assert checkpoint.paths == [run_dir]
    assert checkpoint.saved[-1]["last_key"] == ""
    assert (settings.dst / "a/-/a-1.tgz").is_file()
    assert not (settings.dst / "b/-/b-1.tgz").exists()

    monkeypatch.setattr(remote, "download", download)
    engine.run(settings, 3600, 0, "sync", run_dir)
    assert checkpoint.saved[-1]["phase"] == "incremental"
    assert (settings.dst / "b/-/b-1.tgz").is_file()
    assert remote.downloads["a/-/a-1.tgz"] == 1


def test_top_level_run_does_not_hide_failures_at_the_budget_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings.parse(REGISTRY, str(tmp_path / "npm"), "mirror.test", "/npm", {"concurrency": 1})
    remote = _Upstream()
    remote.publish()
    checkpoint = _CheckpointHarness(settings)
    calls = 0

    def finite_catalog(after: str, limit: int) -> tuple[list[tuple[str, str]], bool]:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RunLimit
        return [("demo", "1-abc")], False

    monkeypatch.setattr(engine, "CheckpointClient", checkpoint.client)
    monkeypatch.setattr(engine, "Registry", lambda *args: remote)
    monkeypatch.setattr(remote, "catalog", finite_catalog)
    monkeypatch.setattr(remote, "document", Mock(side_effect=RegistryError("HTTP 503")))

    with pytest.raises(RuntimeError, match="1 npm packages awaiting retry"):
        engine.run(settings, 3600, 0, "sync", tmp_path / "run")
    assert checkpoint.saved[-1]["last_key"] == "demo"
    assert checkpoint.saved[-1]["retry"]["demo"]["attempts"] == 1


def test_scheduled_run_requires_a_checkpoint_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings.parse(REGISTRY, str(tmp_path / "npm"), "mirror.test", "/npm", {})
    monkeypatch.setattr(engine, "Store", Mock(side_effect=AssertionError("unexpected storage access")))

    with pytest.raises(ValueError, match="checkpoint run directory"):
        engine.run(settings, 3600, 0, "sync")


@pytest.mark.parametrize("mode", ["verify", "refresh"])
def test_standalone_run_does_not_open_a_checkpoint_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    settings = Settings.parse(REGISTRY, str(tmp_path / "npm"), "mirror.test", "/npm", {})
    remote = _Upstream()
    monkeypatch.setattr(engine, "CheckpointClient", Mock(side_effect=AssertionError("unexpected checkpoint")))
    monkeypatch.setattr(engine, "Registry", lambda *args: remote)

    engine.run(settings, 3600, 0, mode)


def test_rate_limit_survives_a_worker_restart(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.remote.publish()
    until = job.clock + 7200
    with monkeypatch.context() as patch:
        patch.setattr(job.remote, "catalog", Mock(side_effect=engine.RateLimited(until)))
        with pytest.raises(engine.RateLimited):
            job.sync()
        assert job.saved[-1]["retry_at"] == until
        with pytest.raises(engine.RateLimited):
            job.sync()
        assert job.remote.catalog.call_count == 1
    job.clock = until
    job.sync()
    assert job.saved[-1]["retry_at"] == 0
    assert job.index.exists()


def test_one_package_uses_bounded_parallel_downloads(job: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job.settings = replace(job.settings, concurrency=2)
    job.remote.publish(versions=("1", "2", "3", "4"))
    gate = threading.Barrier(2, timeout=5)
    download = job.remote.download

    def concurrent(archive: Tarball, output: BinaryIO) -> None:
        assert not job.index.exists()
        gate.wait()
        download(archive, output)

    monkeypatch.setattr(job.remote, "download", concurrent)
    job.sync()
    assert len(job.store.read_index("demo")["versions"]) == 4
    assert len(job.remote.downloads) == 4
