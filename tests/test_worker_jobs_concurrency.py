"""Concurrent _jobs access is thread-safe."""

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from mirror.worker import process


@pytest.fixture(autouse=True)
def isolate_jobs_state():
    """Clear `_jobs` before and after each test to defend against contamination
    from sibling tests (notably `tests/test_socket.py`'s module-load tricks
    that mutate `sys.modules` and can leave stale entries behind).
    """
    with process._jobs_lock:
        process._jobs.clear()
    yield
    with process._jobs_lock:
        process._jobs.clear()


class _FakePopen:
    def __init__(self, *args, **kwargs):
        self.pid = 1
        self.returncode = None
        self.stdin = None
        self.stdout = None
        self.stderr = None

    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0


def test_concurrent_create_and_get_no_race():
    def _create(i):
        process.create(f"j{i}", ["true"], {}, os.getuid(), os.getgid(), 0)

    def _get(i):
        process.get(f"j{i}")
        process.get_all()

    with patch("mirror.worker.process.subprocess.Popen", _FakePopen), ThreadPoolExecutor(max_workers=20) as executor:
        futures = [executor.submit(action, i) for i in range(50) for action in (_create, _get)]
        for future in futures:
            future.result(timeout=10.0)

    try:
        with process._jobs_lock:
            assert len(process._jobs) == 50
    finally:
        with process._jobs_lock:
            for i in range(50):
                process._jobs.pop(f"j{i}", None)


def test_duplicate_create_rejected():
    with patch("mirror.worker.process.subprocess.Popen", _FakePopen):
        process.create("dup", ["true"], {}, os.getuid(), os.getgid(), 0)
        try:
            try:
                process.create("dup", ["true"], {}, os.getuid(), os.getgid(), 0)
                raise AssertionError("expected ValueError")
            except ValueError:
                pass
        finally:
            with process._jobs_lock:
                process._jobs.pop("dup", None)


@pytest.mark.parametrize("fail_start", [False, True])
def test_prune_and_stop_during_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_start: bool) -> None:
    """A reservation cannot be pruned, and a racing stop waits for launch."""
    preparing = threading.Event()
    resume = threading.Event()
    stopping = threading.Event()
    original = process.Job._missing_directories

    def prepare(job: process.Job, directory: Path) -> list[Path]:
        preparing.set()
        assert resume.wait(timeout=5)
        if fail_start:
            raise OSError("cannot prepare log")
        return original(job, directory)

    def stop(job: process.Job) -> None:
        stopping.set()
        job.stop(timeout=0.5)

    monkeypatch.setattr(process.Job, "_missing_directories", prepare)
    with ThreadPoolExecutor(max_workers=2) as pool:
        launch = pool.submit(
            process.create, "starting", ["sleep", "5"], {}, os.getuid(),
            os.getgid(), 0, log_path=tmp_path / "job.log",
        )
        try:
            assert preparing.wait(timeout=2)
            with patch("mirror.socket.worker.send_finished_notification") as notify:
                process.prune_finished()
                notify.assert_not_called()
            job = process.get("starting")
            assert job is not None
            stopped = pool.submit(stop, job)
            assert stopping.wait(timeout=2)
            assert not stopped.done()
        finally:
            resume.set()

        stopped.result(timeout=2)
        if fail_start:
            with pytest.raises(OSError, match="cannot prepare log"):
                launch.result(timeout=2)
            assert process.get("starting") is None
        else:
            assert launch.result(timeout=2) is job
            assert job.process.poll() is not None


@pytest.mark.parametrize("leader_exits_first", [False, True])
def test_stop_kills_descendants_after_group_leader_exits(tmp_path: Path, leader_exits_first: bool) -> None:
    """A child ignoring TERM must not keep writing after the parent exits."""
    ready = tmp_path / "ready"
    survived = tmp_path / "survived"
    child = (
        "import signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(ready)!r}).touch(); time.sleep(0.8); Path({str(survived)!r}).touch()"
    )
    parent = (
        "import subprocess, signal; "
        f"subprocess.Popen([{sys.executable!r}, '-c', {child!r}]); "
        + ("" if leader_exits_first else "signal.pause()")
    )
    job = process.create("group", [sys.executable, "-c", parent], {}, os.getuid(), os.getgid(), 0)
    try:
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        if leader_exits_first:
            assert job.process.wait(timeout=2) == 0
            process.prune_finished()
            assert process.get("group") is job
            assert job.is_running
    finally:
        job.stop(timeout=0.1)
    assert not job.is_running
    time.sleep(0.9)
    assert not survived.exists()


def test_finished_group_ignores_zombie_only_members(finished_job_factory: Callable[[str], process.Job]) -> None:
    """A zombie alone in the process group must not keep a job active."""
    job = finished_job_factory("zombie")
    # Leave a real group member unreaped until after the completion notification.
    with subprocess.Popen(["true"], start_new_session=True) as zombie:
        result = os.waitid(os.P_PID, zombie.pid, os.WEXITED | os.WNOWAIT)
        assert result.si_pid == zombie.pid
        job._process_group_id = os.getpgid(zombie.pid)
        os.killpg(job._process_group_id, 0)
        with patch("mirror.socket.worker.send_finished_notification") as notify:
            process.prune_finished()
            process.prune_finished()
        notify.assert_called_once_with(job.id, True, 0)
        assert process.get(job.id) is None
        assert not job.is_running


def test_group_scan_ignores_unrelated_and_vanished_processes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unrelated = tmp_path / "10"
    unrelated.mkdir()
    (unrelated / "stat").mkdir()
    zombie = tmp_path / "20"
    zombie.mkdir()
    (zombie / "stat").write_bytes(b"20 (worker ) \xff (name)) Z 1 77 77 0")
    (tmp_path / "30").mkdir()

    monkeypatch.setattr(process, "_PROC_ROOT", tmp_path)
    monkeypatch.setattr(process.os, "getpgid", lambda pid: 88 if pid == 10 else 77)

    assert process._process_group_has_only_zombies(77)


@pytest.mark.parametrize("state", ["live", "unreadable", "reused"])
def test_group_scan_requires_all_members_to_be_zombies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    (tmp_path / "20").mkdir()
    (tmp_path / "20" / "stat").write_bytes(b"20 (zombie) Z 1 77 77 0")
    (tmp_path / "30").mkdir()
    stat = tmp_path / "30" / "stat"
    if state == "unreadable":
        stat.mkdir()
    elif state == "reused":
        stat.write_bytes(b"30 (other) Z 1 88 88 0")
    else:
        stat.write_bytes(b"30 (running) S 1 77 77 0")
    monkeypatch.setattr(process, "_PROC_ROOT", tmp_path)
    monkeypatch.setattr(process.os, "getpgid", lambda pid: 77)

    assert not process._process_group_has_only_zombies(77)
