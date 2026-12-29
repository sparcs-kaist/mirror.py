"""ftpsync work directories survive Master restarts and are cleaned on completion."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

import mirror
import mirror.sync.ftpsync as ftpsync_mod


@pytest.fixture(autouse=True)
def ftpsync_runtime(monkeypatch):
    monkeypatch.setattr(mirror, "conf", MagicMock(uid=1000, gid=1000), raising=False)
    monkeypatch.setattr(mirror.sync, "_standalone_mode", False)
    ftpsync_mod._ftpsync_handles.clear()


def _make_pkg(pkgid: str = "ft"):
    pkg = MagicMock()
    pkg.pkgid = pkgid
    pkg.name = "FtPkg"
    pkg.settings.src = "src"
    pkg.settings.dst = "/tmp/dst"
    pkg.settings.options = {
        "email": "a@b",
        "hub": "h",
        "path": "/p",
    }
    return pkg


def test_tempdir_under_state_path_and_cleanup_via_handle_map(monkeypatch, tmp_path):
    monkeypatch.setattr(mirror, "STATE_PATH", tmp_path, raising=False)

    pkg = _make_pkg("ftp_temp")

    captured_path = {}

    def fake_setup(path, p, log_dir=None, log_name=None, logger=None):
        captured_path["path"] = path

    monkeypatch.setattr(ftpsync_mod, "setup_ftpsync", fake_setup)
    monkeypatch.setattr("mirror.socket.worker.execute_command", MagicMock())

    logger = MagicMock(handlers=[])
    ftpsync_mod.execute(pkg, logger)

    # Verify temp path is under STATE_PATH
    p = captured_path["path"]
    assert str(p).startswith(str(tmp_path)), f"{p} should be under {tmp_path}"
    assert p.exists()

    # No dynamic attribute was explicitly set on Package
    assert "_ftpsync_tmp" not in pkg._mock_children, "Package should not gain _ftpsync_tmp"

    # Handle map records the entry
    assert pkg.pkgid in ftpsync_mod._ftpsync_handles

    # Cleanup via on_sync_done
    ftpsync_mod.on_sync_done(pkg, logger, True, 0)
    assert pkg.pkgid not in ftpsync_mod._ftpsync_handles
    assert not p.exists()


@pytest.mark.parametrize("success", [True, False])
def test_tempdir_survives_lost_master_memory_and_is_rediscovered(monkeypatch, tmp_path, success):
    monkeypatch.setattr(mirror, "STATE_PATH", tmp_path, raising=False)
    pkg = _make_pkg("restart-pkg")
    captured_path = {}

    def fake_setup(path, package, log_dir=None, log_name=None, logger=None):
        captured_path["path"] = path
        (path / "bin").mkdir()
        (path / "bin" / "ftpsync").write_text("#!/bin/sh\n")

    monkeypatch.setattr(ftpsync_mod, "setup_ftpsync", fake_setup)
    monkeypatch.setattr("mirror.socket.worker.execute_command", MagicMock())
    logger = MagicMock(handlers=[])

    ftpsync_mod.execute(pkg, logger)
    path = captured_path["path"]
    ftpsync_mod._ftpsync_handles.clear()

    assert path.exists()
    assert (path / "bin" / "ftpsync").exists()

    ftpsync_mod.on_sync_done(pkg, logger, success, 0 if success else -15)

    assert not path.exists()


def test_delegation_failure_cleans_tempdir(monkeypatch, tmp_path):
    monkeypatch.setattr(mirror, "STATE_PATH", tmp_path, raising=False)
    pkg = _make_pkg("failed-pkg")

    monkeypatch.setattr(ftpsync_mod, "setup_ftpsync", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "mirror.socket.worker.execute_command",
        MagicMock(side_effect=ConnectionError("worker unavailable")),
    )
    on_done = MagicMock()
    monkeypatch.setattr("mirror.sync.on_sync_done", on_done)

    ftpsync_mod.execute(pkg, MagicMock(handlers=[]))

    assert not list(tmp_path.glob("mirror_ftpsync_*"))
    assert pkg.pkgid not in ftpsync_mod._ftpsync_handles
    on_done.assert_called_once_with(pkg.pkgid, success=False, returncode=None)


def test_standalone_duplicate_completion_does_not_rediscover_other_workdir(monkeypatch, tmp_path):
    monkeypatch.setattr(mirror, "STATE_PATH", tmp_path, raising=False)
    monkeypatch.setattr(mirror.sync, "_standalone_mode", True)
    pkg = _make_pkg("shared-pkg")
    other_path = tmp_path / f"{ftpsync_mod._workdir_prefix(pkg.pkgid)}other"
    other_path.mkdir()
    logger = MagicMock(handlers=[])

    ftpsync_mod.on_sync_done(pkg, logger, False, 1)
    ftpsync_mod.on_sync_done(pkg, logger, False, 1)

    assert other_path.exists()


def test_apply_owner_recursive_covers_whole_tree(monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "etc").mkdir()
    (tmp_path / "bin" / "ftpsync").write_text("#!/bin/sh\n")
    (tmp_path / "etc" / "ftpsync.conf").write_text("TO=/x\n")

    seen = []
    import mirror.logger.handler as handler_mod

    monkeypatch.setattr(
        handler_mod, "apply_configured_owner", lambda p: seen.append(Path(p))
    )

    ftpsync_mod._apply_owner_recursive(tmp_path)

    expected = {
        tmp_path,
        tmp_path / "bin",
        tmp_path / "etc",
        tmp_path / "bin" / "ftpsync",
        tmp_path / "etc" / "ftpsync.conf",
    }
    assert set(seen) == expected


def test_late_completion_after_removal_cleans_workdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(mirror, "STATE_PATH", tmp_path)
    monkeypatch.setattr(mirror, "packages", mirror.structure.Packages({}), raising=False)
    workdir = ftpsync_mod._create_workdir("removed")
    ftpsync_mod._ftpsync_handles.clear()
    with monkeypatch.context() as standalone:
        standalone.setattr(mirror.sync, "_standalone_mode", True)
        other = ftpsync_mod._create_workdir("removed")
        ftpsync_mod._ftpsync_handles.clear()

    mirror.sync.on_sync_done("removed", False, -15)

    assert not workdir.exists()
    assert other.exists()
