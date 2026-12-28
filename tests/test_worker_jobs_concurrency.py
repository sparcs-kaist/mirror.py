"""Concurrent _jobs access is thread-safe."""
import threading
import os
import time
import sys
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
    threads = []
    errors = []

    def _create(i):
        try:
            process.create(f"j{i}", ["true"], {}, os.getuid(), os.getgid(), 0)
        except Exception as exc:
            errors.append((i, exc))

    def _get(i):
        try:
            process.get(f"j{i}")
            process.get_all()
        except Exception as exc:
            errors.append((i, exc))

    for i in range(50):
        threads.append(threading.Thread(target=_create, args=(i,)))
        threads.append(threading.Thread(target=_get, args=(i,)))

    with patch("mirror.worker.process.subprocess.Popen", _FakePopen):
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

    try:
        assert not errors, f"errors: {errors}"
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
