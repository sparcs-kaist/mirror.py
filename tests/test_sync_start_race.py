"""Sync start race rejection + leak-free cleanup on early failure."""
import threading
from unittest.mock import patch, MagicMock

import pytest

import mirror
from mirror.sync import start
import mirror.sync as sync_mod

pytestmark = pytest.mark.usefixtures("clean_sync_state", "mock_mirror_log")


def _make_pkg(pkgid: str = "race"):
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


def test_concurrent_start_rejects_second_call():
    pkg = _make_pkg("race1")
    started_event = threading.Event()
    release_event = threading.Event()
    runners = []

    def block_execute(*a, **kw):
        runners.append(threading.current_thread())
        started_event.set()
        release_event.wait(timeout=5.0)

    import mirror.plugin
    fake_record = MagicMock()
    fake_record.execute = MagicMock(side_effect=block_execute)
    fake_record.on_sync_done = None

    import mirror
    with patch.dict("mirror.plugin._registry", {"rsync": fake_record}, clear=False), \
         patch("mirror.logger.create_logger") as mk, \
         patch.object(mirror, "sync", sync_mod):
        mk.return_value = MagicMock(handlers=[])

        try:
            start(pkg)
            assert started_event.wait(timeout=2.0), "sync runner thread did not start"
            with pytest.raises(RuntimeError, match="already in progress"):
                start(pkg)
        finally:
            release_event.set()
            for runner in runners:
                runner.join(timeout=2.0)
                assert not runner.is_alive(), "sync runner thread did not finish"
        assert not sync_mod.is_preparing(pkg.pkgid)


def test_status_error_when_execute_raises_immediately():
    pkg = _make_pkg("race2")
    error_status = threading.Event()
    runners = []

    def set_status(status, logfile=None) -> None:
        pkg.status = status
        if status == "ERROR":
            runners.append(threading.current_thread())
            error_status.set()

    pkg.set_status.side_effect = set_status
    import mirror.plugin
    fake_record = MagicMock()
    fake_record.execute = MagicMock(side_effect=RuntimeError("boom"))
    fake_record.on_sync_done = None

    fake_packages = MagicMock()
    fake_packages.get = MagicMock(return_value=pkg)

    import mirror
    with patch.dict("mirror.plugin._registry", {"rsync": fake_record}, clear=False), \
         patch("mirror.logger.create_logger") as mk, \
         patch("mirror.logger.get", return_value=MagicMock(handlers=[])), \
         patch("mirror.logger.close_logger", return_value="/tmp/fake.log"), \
         patch.object(mirror, "packages", fake_packages, create=True), \
         patch.object(mirror, "sync", sync_mod):
        mk.return_value = MagicMock(handlers=[])
        start(pkg)
        assert error_status.wait(timeout=2.0), (
            "execute failure did not transition to ERROR"
        )
        runner, = runners
        runner.join(timeout=2.0)
        assert not runner.is_alive()
        assert not sync_mod.is_preparing(pkg.pkgid)

    assert pkg.status == "ERROR", (
        f"expected status ERROR after execute failure, got {pkg.status!r}"
    )
