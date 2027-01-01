"""Tests for the daemon orphan-ERROR transition with runninglog handling.

Verifies that when a package is stuck in SYNC with no worker, the daemon:
- reattaches the FileHandler if logger has no handlers but runninglog is set
- closes the logger
- clears runninglog
- transitions to ERROR
"""

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import mirror
import mirror.sync
from mirror.command.daemon import (
    MISMATCH_GRACE_SECONDS,
    SETUP_GRACE_SECONDS,
    _mismatch_first_seen,
    daemon,
)
from mirror.sync import ftpsync


def _make_orphan_pkg(pkgid: str, stale_ms: float, runninglog: str) -> MagicMock:
    """Build a Package stub stuck in SYNC with a runninglog path set.

    Args:
        pkgid(str): Package identifier.
        stale_ms(float): Package timestamp in milliseconds (old enough to exceed SETUP_GRACE_SECONDS).
        runninglog(str): Path string stored in statusinfo.runninglog.

    Returns:
        package(MagicMock): Stub where is_syncing() always returns True.
    """
    pkg = MagicMock()
    pkg.pkgid = pkgid
    pkg.status = "SYNC"
    pkg.timestamp = stale_ms
    pkg.is_disabled.return_value = False
    pkg.is_syncing.return_value = True
    pkg.set_status = MagicMock()
    pkg.statusinfo = MagicMock()
    pkg.statusinfo.runninglog = runninglog
    return pkg


@pytest.mark.parametrize("failure", [None, "reattach", "close"])
def test_daemon_orphan_error_clears_runninglog_and_reattaches(daemon_master_server, daemon_dependencies, failure: str | None) -> None:
    """An orphan must transition to ERROR even if log cleanup fails."""
    _mismatch_first_seen.clear()

    pkgid = "orphan-test-pkg"
    runninglog_path = "/tmp/orphan-x.log"
    stale_ms = (time.time() - (SETUP_GRACE_SECONDS + 10)) * 1000
    pkg = _make_orphan_pkg(pkgid, stale_ms, runninglog_path)
    mirror.packages = {pkgid: pkg}

    # pkg_logger returned by mirror.logger.get; simulate no active handlers
    # so the reattach branch fires. reattach_logger adds a handler in practice,
    # so the side_effect simulates that so close_logger's guard passes.
    fake_pkg_logger = MagicMock()
    fake_pkg_logger.handlers = []

    def _fake_reattach(logger: MagicMock, path: Path, pkgid: str) -> bool:
        if failure == "reattach":
            raise OSError("Cannot reopen log")
        logger.handlers.append(MagicMock())
        return True

    mock_reattach = MagicMock(side_effect=_fake_reattach)
    mock_close = MagicMock(side_effect=OSError("Cannot close log") if failure == "close" else None)

    base_time = time.time()
    time_values = [
        base_time,  # iteration 1: note_mismatch
        base_time + MISMATCH_GRACE_SECONDS + 1,  # iteration 2: now (branch check)
        base_time + MISMATCH_GRACE_SECONDS + 1,  # iteration 2: now (sync_age)
    ]
    time_index = [0]

    def fake_time():
        val = time_values[min(time_index[0], len(time_values) - 1)]
        time_index[0] += 1
        return val

    sleep_calls = [0]

    def fake_sleep(_):
        sleep_calls[0] += 1
        if sleep_calls[0] >= 2:
            raise KeyboardInterrupt

    with patch("mirror.socket.worker.is_worker_running", return_value=False), \
         patch("mirror.socket.worker.get_progress", return_value={"syncing": False}), \
         patch("mirror.logger.get", return_value=fake_pkg_logger), \
         patch("mirror.logger.exists", return_value=False), \
         patch("mirror.logger.reattach_logger", mock_reattach), \
         patch("mirror.logger.close_logger", mock_close), \
         patch("time.time", side_effect=fake_time), \
         patch("time.sleep", side_effect=fake_sleep), \
         patch("sys.exit"):
        try:
            daemon("config.json")
        except KeyboardInterrupt:
            pass

    _mismatch_first_seen.clear()

    mock_reattach.assert_called_once_with(
        fake_pkg_logger, Path(runninglog_path), pkgid
    )
    if failure == "reattach":
        mock_close.assert_not_called()
    else:
        mock_close.assert_called_once_with(fake_pkg_logger)
    assert pkg.statusinfo.runninglog is None
    pkg.set_status.assert_called_once_with("ERROR")


@pytest.mark.usefixtures("daemon_dependencies", "stub_mirror_event", "clean_sync_state")
@pytest.mark.parametrize("restarted", [False, True])
def test_orphan_ftpsync_cleanup_after_master_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restarted: bool) -> None:
    """Only an absent job from the same attempt may lose its work directory."""
    monkeypatch.setattr(mirror, "STATE_PATH", tmp_path)
    monkeypatch.setattr(mirror, "RUN_PATH", tmp_path)
    monkeypatch.setattr(ftpsync, "_ftpsync_handles", {})
    now = time.time()
    pkg = mirror.structure.Package(
        pkgid="orphan", name="orphan", href="", link=[], synctype="ftpsync",
        syncrate=60, status="SYNC", timestamp=(now - SETUP_GRACE_SECONDS - 1) * 1000,
        settings=mirror.structure.PackageSettings(hidden=False, src="src", dst="dst"),
    )
    mirror.packages = {pkg.pkgid: pkg}
    old = ftpsync._create_workdir(pkg.pkgid)
    other = ftpsync._create_workdir("other")
    ftpsync._ftpsync_handles.clear()
    monkeypatch.setitem(_mismatch_first_seen, pkg.pkgid, now - MISMATCH_GRACE_SECONDS - 1)

    def get_progress(pkgid: str) -> dict:
        if restarted:
            pkg.timestamp = now * 1000
        return {"job_id": pkgid, "syncing": False, "status": "not_found"}

    with (
        patch("mirror.socket.init"),
        patch("signal.signal"),
        patch("mirror.socket.worker.is_worker_running", return_value=True),
        patch("mirror.socket.worker.get_progress", side_effect=get_progress),
        patch("time.sleep", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        daemon("config.json")

    assert other.is_dir()
    if restarted:
        assert pkg.status == "SYNC"
        assert old.is_dir()
        return

    assert pkg.status == "ERROR"
    assert not old.exists()
    replacement = ftpsync._create_workdir(pkg.pkgid)
    mirror.sync.on_sync_done(pkg.pkgid, success=True, returncode=0)
    assert pkg.status == "ERROR"
    assert replacement.is_dir()
