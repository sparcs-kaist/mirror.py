from unittest.mock import MagicMock

import pytest

from mirror.command.daemon import should_auto_sync


def make_package(syncrate: int, lastsync: float, status: str) -> MagicMock:
    """Build a minimal Package stub for should_auto_sync tests.

    Args:
        syncrate(int): Sync interval in seconds; negative means PUSH mode.
        lastsync(float): Epoch seconds of the last sync.
        status(str): Current package status string.

    Returns:
        package(MagicMock): Stub exposing syncrate, lastsync, and status.
    """
    pkg = MagicMock()
    pkg.syncrate = syncrate
    pkg.lastsync = lastsync
    pkg.status = status
    pkg.statusinfo.lasterrortime = 0.0
    return pkg


@pytest.mark.parametrize(
    (
        "now",
        "syncrate",
        "lastsync",
        "status",
        "lasterrortime",
        "errorcontinuetime",
        "expected",
    ),
    [
        pytest.param(1000.0, -1, 0.0, "ACTIVE", 0.0, 60, False, id="push-active"),
        pytest.param(10000.0, -1, 0.0, "ERROR", 0.0, 60, False, id="push-error"),
        pytest.param(1000.0, 0, 0.0, "ACTIVE", 0.0, 60, False, id="manual-active"),
        pytest.param(10000.0, 0, 0.0, "ERROR", 0.0, 60, False, id="manual-error"),
        pytest.param(1000.0, 60, 970.0, "ACTIVE", 0.0, 60, False, id="interval-pending"),
        pytest.param(1000.0, 60, 940.0, "ACTIVE", 0.0, 60, False, id="interval-boundary"),
        pytest.param(1000.0, 60, 910.0, "ACTIVE", 0.0, 60, True, id="interval-elapsed"),
        pytest.param(1000.0, 600, 880.0, "ERROR", 0.0, 60, True, id="error-retry-due"),
        pytest.param(1000.0, 10, 989.0, "ERROR", 0.0, 60, False, id="error-retry-pending"),
        pytest.param(1000.0, 10, 940.0, "ERROR", 0.0, 60, False, id="error-retry-boundary"),
        pytest.param(1000.0, 10, 0.0, "ERROR", 989.0, 60, False, id="error-transition-time"),
    ],
)
def test_should_auto_sync_boundaries(
    now: float,
    syncrate: int,
    lastsync: float,
    status: str,
    lasterrortime: float,
    errorcontinuetime: int,
    expected: bool,
) -> None:
    pkg = make_package(syncrate=syncrate, lastsync=lastsync, status=status)
    pkg.statusinfo.lasterrortime = lasterrortime

    assert should_auto_sync(pkg, now, errorcontinuetime) is expected
