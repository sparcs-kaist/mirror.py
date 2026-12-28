"""Tests that start() acquires _reload_state_lock around set_status calls."""
import threading
from unittest.mock import MagicMock, patch

import pytest

import mirror
import mirror.config
import mirror.sync as sync_mod
from mirror.sync import start

pytestmark = pytest.mark.usefixtures("clean_sync_state", "mock_mirror_log")


def _make_pkg(pkgid: str = "test-pkg"):
    pkg = MagicMock()
    pkg.pkgid = pkgid
    pkg.name = f"Pkg {pkgid}"
    pkg.synctype = "rsync"
    pkg.status = "UNKNOWN"

    def _set_status(status, logfile=None):
        pkg.status = status

    pkg.set_status = MagicMock(side_effect=_set_status)
    pkg.is_syncing.side_effect = lambda: pkg.status == "SYNC"
    return pkg


def test_start_acquires_reload_state_lock():
    """start() must hold _reload_state_lock when calling set_status("SYNC")."""
    pkg = _make_pkg("lock-test-1")

    real_lock = mirror.config._reload_state_lock

    # Patch set_status to signal a contending thread and check lock ownership.
    contender_go = threading.Event()
    contender_done = threading.Event()
    contender_result: list[bool] = []

    def _patched_set_status(status, logfile=None):
        # Signal contender and wait for its result.
        contender_go.set()
        contender_done.wait(timeout=2.0)
        pkg.status = status

    pkg.set_status = MagicMock(side_effect=_patched_set_status)
    pkg.is_syncing.side_effect = lambda: pkg.status == "SYNC"

    def _contender():
        contender_go.wait(timeout=2.0)
        # Try to acquire _reload_state_lock from a different thread.
        # If start() holds it, this should fail (non-blocking).
        got = real_lock.acquire(blocking=False)
        contender_result.append(got)
        if got:
            real_lock.release()
        contender_done.set()

    contender_thread = threading.Thread(target=_contender, daemon=True)
    contender_thread.start()

    fake_record = MagicMock()
    fake_record.execute = MagicMock(side_effect=lambda *a, **kw: None)
    fake_record.on_sync_done = None

    with patch.dict("mirror.plugin._registry", {"rsync": fake_record}, clear=False), \
         patch("mirror.logger.create_logger", return_value=MagicMock(handlers=[])), \
         patch.object(mirror, "sync", sync_mod):
        start(pkg)

    contender_thread.join(timeout=3.0)

    # contender_result[0] == False means the lock was held (contender blocked) —
    # which is what we want. If True, the lock was NOT held during set_status.
    assert len(contender_result) == 1
    assert contender_result[0] is False, (
        "_reload_state_lock was NOT held during set_status('SYNC') in start()"
    )


def test_failure_path_acquires_reload_state_lock():
    """The failure-path set_status('ERROR') in start() must hold _reload_state_lock."""
    pkg = _make_pkg("lock-test-2")

    real_lock = mirror.config._reload_state_lock

    contender_go = threading.Event()
    contender_done = threading.Event()
    contender_result: list[bool] = []

    def _patched_set_status(status, logfile=None):
        if status == "ERROR":
            # Signal contender and wait for its result.
            contender_go.set()
            contender_done.wait(timeout=2.0)
        pkg.status = status

    pkg.set_status = MagicMock(side_effect=_patched_set_status)
    pkg.is_syncing.side_effect = lambda: pkg.status == "SYNC"

    def _contender():
        contender_go.wait(timeout=2.0)
        got = real_lock.acquire(blocking=False)
        contender_result.append(got)
        if got:
            real_lock.release()
        contender_done.set()

    contender_thread = threading.Thread(target=_contender, daemon=True)
    contender_thread.start()

    # Patch create_logger to raise so the failure path (started=False) executes.
    with patch("mirror.logger.create_logger", side_effect=RuntimeError("logger failed")), \
         patch.dict("mirror.plugin._registry", {"rsync": MagicMock()}, clear=False), \
         patch.object(mirror, "sync", sync_mod):
        # create_logger raises (under lock), the in-lock except block then calls
        # set_status("ERROR") while still holding _reload_state_lock.
        # We need pkg to start as not-syncing so start() doesn't reject.
        pkg.status = "UNKNOWN"
        with pytest.raises(RuntimeError, match="logger failed"):
            start(pkg)

    contender_thread.join(timeout=3.0)

    assert len(contender_result) == 1
    assert contender_result[0] is False, (
        "_reload_state_lock was NOT held during set_status('ERROR') in failure path of start()"
    )


def test_thread_start_failure_clears_preparing_marker() -> None:
    """A failed thread launch must not leave the package marked as preparing."""
    pkg = _make_pkg("thread-start-failure")
    pkg_logger = MagicMock(handlers=[])

    class FailingThread:
        def __init__(self, *, target, daemon) -> None:
            self.target = target
            self.daemon = daemon

        def start(self) -> None:
            assert sync_mod.is_preparing(pkg.pkgid)
            raise RuntimeError("thread start failed")

    with patch("mirror.sync.Thread", FailingThread), \
         patch("mirror.logger.create_logger", return_value=pkg_logger), \
         patch("mirror.logger.get_log_path", return_value=None), \
         patch("mirror.logger.get", return_value=pkg_logger), \
         patch.dict("mirror.plugin._registry", {"rsync": MagicMock()}, clear=False), \
         patch.object(mirror, "sync", sync_mod):
        with pytest.raises(RuntimeError, match="thread start failed"):
            start(pkg)

    assert not sync_mod.is_preparing(pkg.pkgid)
    assert pkg.status == "ERROR"
