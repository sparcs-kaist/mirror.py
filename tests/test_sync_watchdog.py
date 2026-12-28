"""Tests for the watchdog pure helper and idempotency registry in mirror.sync."""
from unittest.mock import MagicMock, patch

import pytest

import mirror
import mirror.sync as sync_mod
from mirror.sync import (
    _start_lock,
    _watchdog_fired,
    mark_watchdog_fired,
    on_sync_done,
    release_watchdog_fired,
    should_kill_for_max_runtime,
)


pytestmark = pytest.mark.usefixtures("clean_sync_state", "mock_mirror_log")


# ---------------------------------------------------------------------------
# should_kill_for_max_runtime
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("uptime", "max_runtime_seconds", "expected"),
    [
        (None, 60, False),
        (30.0, 0, False),
        (30.0, 60, False),
        (60.0, 60, False),
        (61.0, 60, True),
        (120.0, -5, False),
    ],
)
def test_should_kill_for_max_runtime_boundaries(
    uptime: float | None,
    max_runtime_seconds: int,
    expected: bool,
) -> None:
    assert should_kill_for_max_runtime(uptime, max_runtime_seconds) is expected


# ---------------------------------------------------------------------------
# mark_watchdog_fired / release_watchdog_fired
# ---------------------------------------------------------------------------

def test_mark_watchdog_fired_first_call_returns_true():
    assert mark_watchdog_fired("p") is True


def test_mark_watchdog_fired_second_call_returns_false():
    mark_watchdog_fired("p")
    assert mark_watchdog_fired("p") is False


def test_release_watchdog_fired_allows_remarking():
    mark_watchdog_fired("p")
    release_watchdog_fired("p")
    assert mark_watchdog_fired("p") is True


def test_release_watchdog_fired_nonexistent_is_noop():
    # Must not raise
    release_watchdog_fired("nonexistent")


# ---------------------------------------------------------------------------
# on_sync_done clears _watchdog_fired
# ---------------------------------------------------------------------------

def _make_pkg(pkgid: str = "testpkg") -> MagicMock:
    pkg = MagicMock()
    pkg.pkgid = pkgid
    pkg.name = f"Pkg {pkgid}"
    pkg.synctype = "rsync"
    pkg.status = "SYNC"
    pkg.statusinfo.runninglog = None
    pkg.set_status = MagicMock()
    pkg.is_syncing.return_value = True
    return pkg


def test_on_sync_done_clears_watchdog_fired():
    pkgid = "p"
    pkg = _make_pkg(pkgid)

    fake_pkg_logger = MagicMock(handlers=[])
    fake_packages = MagicMock()
    fake_packages.get = MagicMock(return_value=pkg)

    # Seed state: pretend a sync is finishing with the watchdog marker set.
    with _start_lock:
        _watchdog_fired.add(pkgid)

    with patch("mirror.plugin.get_record", return_value=None), \
         patch("mirror.logger.get", return_value=fake_pkg_logger), \
         patch("mirror.logger.close_logger", return_value="/tmp/fake.log"), \
         patch.object(mirror, "packages", fake_packages, create=True), \
         patch.object(mirror, "sync", sync_mod):

        on_sync_done(pkgid, success=False, returncode=None)

    with _start_lock:
        assert pkgid not in _watchdog_fired
    pkg.set_status.assert_called_once_with("ERROR", logfile="/tmp/fake.log")
