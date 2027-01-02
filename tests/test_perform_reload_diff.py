"""Tests for mirror.config._perform_reload diff classification and sanitization."""

import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import mirror
import mirror.config
import mirror.structure
import mirror.sync

# ---------------------------------------------------------------------------
# Shared config builders
# ---------------------------------------------------------------------------


def _make_pkg_entry(pkgid: str, src: str = "rsync://src/a", syncrate: str = "PT1H") -> dict:
    return {
        "id": pkgid,
        "name": pkgid,
        "href": f"/{pkgid}",
        "synctype": "rsync",
        "syncrate": syncrate,
        "link": [],
        "settings": {
            "hidden": False,
            "src": src,
            "dst": "/tmp/" + pkgid,
            "options": {},
        },
    }


@pytest.fixture
def make_config(reload_settings_factory):
    def build_config(tmp_path: Path, packages: dict, **settings_overrides) -> dict:
        return {
            "mirrorname": "TestMirror",
            "hostname": "test.local",
            "settings": reload_settings_factory(tmp_path, **settings_overrides),
            "packages": packages,
        }

    return build_config


# ---------------------------------------------------------------------------
# Per-test fixture: set up a known starting state in mirror.config globals
# ---------------------------------------------------------------------------


@pytest.fixture()
def reload_env(tmp_path, monkeypatch, make_config):
    """Initialize mirror.config global state with a single known package."""
    # Restore mirror.toolbox to the real implementation in case a previous test
    # replaced it with a mock (e.g. test_example_config.py does this globally).
    # Use sys.modules directly — import-as returns the attribute (which may be a mock);
    # sys.modules["mirror.toolbox"] always returns the real module object.
    import sys as _sys

    _real_toolbox = _sys.modules["mirror.toolbox"]
    monkeypatch.setattr(mirror, "toolbox", _real_toolbox, raising=False)

    # Paths
    config_path = tmp_path / "config.json"
    stat_path = tmp_path / "stat.json"
    status_path = tmp_path / "status.json"
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    # Seed one package in the running state.
    initial_pkgs = {"pkg-one": _make_pkg_entry("pkg-one")}
    initial_cfg = make_config(tmp_path, initial_pkgs)
    config_path.write_text(json.dumps(initial_cfg))
    stat_path.write_text(json.dumps({"packages": {}}))
    status_path.write_text(json.dumps({}))

    monkeypatch.setattr(mirror.config, "CONFIG_PATH", config_path, raising=False)
    monkeypatch.setattr(mirror.config, "STAT_DATA_PATH", stat_path, raising=False)
    monkeypatch.setattr(mirror.config, "STATUS_PATH", status_path, raising=False)
    monkeypatch.setattr(mirror.config, "SOCKET_PATH", str(tmp_path / "mirror.sock"), raising=False)
    monkeypatch.setattr(mirror, "log", MagicMock(), raising=False)

    # Build a real mirror.conf and mirror.packages from the initial config.
    monkeypatch.setattr(
        mirror,
        "conf",
        mirror.structure.Config.load_from_dict(initial_cfg),
        raising=False,
    )
    monkeypatch.setattr(
        mirror,
        "packages",
        mirror.structure.Packages(
            {
                "pkg-one": {
                    **_make_pkg_entry("pkg-one"),
                    "status": {"status": "UNKNOWN", "statusinfo": {"errorcount": 0, "lastsync": 0.0}},
                }
            }
        ),
        raising=False,
    )

    # Ensure sync auxiliary registries are clean.
    with mirror.sync._start_lock:
        mirror.sync._extra_args.clear()
        mirror.sync._watchdog_fired.clear()

    yield {
        "tmp_path": tmp_path,
        "config_path": config_path,
        "stat_path": stat_path,
        "status_path": status_path,
        "initial_cfg": initial_cfg,
        "initial_pkgs": initial_pkgs,
        "make_config": make_config,
    }

    # Clean up sync state.
    with mirror.sync._start_lock:
        mirror.sync._extra_args.clear()
        mirror.sync._watchdog_fired.clear()


# ---------------------------------------------------------------------------
# Helper: write a new config to disk
# ---------------------------------------------------------------------------


def _write_config(env: dict, packages: dict, **settings_overrides) -> None:
    tmp_path = env["tmp_path"]
    new_cfg = env["make_config"](tmp_path, packages, **settings_overrides)
    env["config_path"].write_text(json.dumps(new_cfg))


# ---------------------------------------------------------------------------
# Test 1: no changes → empty diff
# ---------------------------------------------------------------------------


def test_perform_reload_no_changes(reload_env):
    """Identical config → added/removed/modified are all empty, status=ok."""
    _write_config(reload_env, reload_env["initial_pkgs"])

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    assert result["added"] == []
    assert result["removed"] == []
    assert result["modified"] == []


# ---------------------------------------------------------------------------
# Test 2: detect added package
# ---------------------------------------------------------------------------


def test_perform_reload_detects_added_package(reload_env):
    """Config with a new pkgid → result['added'] contains it."""
    new_pkgs = {
        **reload_env["initial_pkgs"],
        "pkg-new": _make_pkg_entry("pkg-new"),
    }
    _write_config(reload_env, new_pkgs)

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    assert "pkg-new" in result["added"]
    assert result["removed"] == []


# ---------------------------------------------------------------------------
# Test 3: detect removed package (idle)
# ---------------------------------------------------------------------------


def test_perform_reload_detects_removed_package(reload_env):
    """Config without an existing idle pkg → result['removed'] contains it, no kill."""
    mirror.config.generate_and_save_web_status()
    assert "pkg-one" in json.loads(reload_env["status_path"].read_text())
    _write_config(reload_env, {})  # remove pkg-one

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    assert "pkg-one" in result["removed"]
    assert result["added"] == []
    # Not in-flight → killed_inflight must not contain it.
    assert "pkg-one" not in result.get("killed_inflight", [])
    published = json.loads(reload_env["status_path"].read_text())
    assert published["lists"] == []
    assert "pkg-one" not in published


def test_reload_hides_package_only_in_web_status(reload_env: dict) -> None:
    hidden = _make_pkg_entry("pkg-one")
    hidden["settings"]["hidden"] = True
    _write_config(reload_env, {"pkg-one": hidden, "other": _make_pkg_entry("other")})

    assert mirror.config.reload()["status"] == "ok"

    published = json.loads(reload_env["status_path"].read_text())
    assert published["lists"] == ["other"]
    assert "pkg-one" not in published
    assert "pkg-one" in json.loads(reload_env["stat_path"].read_text())["packages"]
    assert mirror.packages.get("pkg-one") is not None


# ---------------------------------------------------------------------------
# Test 4: detect modified package
# ---------------------------------------------------------------------------


def test_perform_reload_detects_modified_package(reload_env):
    """Changing syncrate of an existing pkg → result['modified'] contains it."""
    modified_pkgs = {"pkg-one": _make_pkg_entry("pkg-one", syncrate="PT2H")}
    _write_config(reload_env, modified_pkgs)

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    assert "pkg-one" in result["modified"]


def test_perform_reload_detects_password_change_without_persisting_it(reload_env):
    """Credential changes apply in memory but never enter runtime state."""
    modified = _make_pkg_entry("pkg-one")
    modified["settings"]["options"]["password"] = "new-secret"
    _write_config(reload_env, {"pkg-one": modified})

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    assert "pkg-one" in result["modified"]
    assert mirror.packages.get("pkg-one").settings.options["password"] == "new-secret"
    assert "new-secret" not in reload_env["stat_path"].read_text()


def test_perform_reload_detects_disabled_flip(reload_env):
    """Flipping only the disabled flag must be reported in result['modified']."""
    flipped = {"pkg-one": {**_make_pkg_entry("pkg-one"), "disabled": True}}
    _write_config(reload_env, flipped)

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    assert "pkg-one" in result["modified"]
    assert mirror.packages.get("pkg-one").is_disabled() is True


def test_perform_reload_preserves_lastsync_and_applies_config_changes(reload_env):
    """Reload must keep runtime stat fields without hiding config edits."""
    reload_env["stat_path"].write_text(json.dumps({
        "packages": {
            "pkg-one": {
                **_make_pkg_entry("pkg-one", src="rsync://old/a", syncrate="PT1H"),
                "lastsync": 2222.0,
                "timestamp": 3333.0,
                "status": {"status": "ACTIVE", "statusinfo": {"errorcount": 0}},
            }
        }
    }))
    mirror.config._load_from_dict(reload_env["initial_cfg"], load_plugins=False)
    modified_pkgs = {
        "pkg-one": _make_pkg_entry("pkg-one", src="rsync://new/a", syncrate="PT2H")
    }
    _write_config(reload_env, modified_pkgs)

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    pkg = mirror.packages.get("pkg-one")
    assert pkg.lastsync == 2222.0
    assert pkg.timestamp == 3333.0
    assert pkg.status == "ACTIVE"
    assert pkg.syncrate == 7200
    assert pkg.settings.src == "rsync://new/a"


def test_reload_keeps_completion_before_async_save(reload_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply a reload after completion but before the POST listener can save."""
    monkeypatch.setattr(mirror.event, "post_event", MagicMock())
    pkg = mirror.packages["pkg-one"]
    pkg.set_status("SYNC")
    mirror.config.save_stat_data()
    pkg.lastsync = 123456.0
    pkg.set_status("ACTIVE", logfile=Path("/tmp/done.log"))
    expected = mirror.config._to_stat_package_dict(pkg.to_dict())

    assert mirror.config.reload()["status"] == "ok"

    assert mirror.config._to_stat_package_dict(mirror.packages["pkg-one"].to_dict()) == expected
    assert json.loads(reload_env["stat_path"].read_text())["packages"]["pkg-one"] == expected
    assert json.loads(reload_env["status_path"].read_text())["pkg-one"]["status"] == "ACTIVE"


# ---------------------------------------------------------------------------
# Test 5: path-setting change → warns and ignores
# ---------------------------------------------------------------------------


def test_perform_reload_path_setting_change_warns_and_ignores(reload_env):
    """Changed socket_path/logfolder emits warnings but runtime values are unchanged."""
    original_socket = mirror.config.SOCKET_PATH
    original_logfolder = str(mirror.conf.logfolder)

    _write_config(
        reload_env,
        reload_env["initial_pkgs"],
        socket_path="/tmp/different.sock",
        logfolder="/tmp/different_logs",
    )

    result = mirror.config._perform_reload()

    # Warnings must mention each changed field.
    warned_keys = " ".join(result.get("warnings", []))
    assert "socket_path" in warned_keys
    assert "logfolder" in warned_keys

    # Runtime values must NOT have changed.
    assert mirror.config.SOCKET_PATH == original_socket
    assert str(mirror.conf.logfolder) == original_logfolder


# ---------------------------------------------------------------------------
# Test 6: plugin-config change → warns and ignores
# ---------------------------------------------------------------------------


def test_perform_reload_plugin_change_warns_and_ignores(reload_env):
    """Changed plugins block emits a warning; the plugin registry is untouched."""
    import mirror.plugin

    registry_before = dict(mirror.plugin._registry)

    # Write config with a non-empty plugins dict (different from current empty state).
    new_cfg = reload_env["make_config"](
        reload_env["tmp_path"],
        reload_env["initial_pkgs"],
    )
    new_cfg["settings"]["plugins"] = {"fake-plugin": {"enabled": True}}
    reload_env["config_path"].write_text(json.dumps(new_cfg))

    result = mirror.config._perform_reload()

    warned = " ".join(result.get("warnings", []))
    assert "plugins" in warned
    # Registry must be unchanged.
    assert mirror.plugin._registry == registry_before


# ---------------------------------------------------------------------------
# Test 7: kills removed in-flight package
# ---------------------------------------------------------------------------


def test_perform_reload_kills_removed_inflight(reload_env, monkeypatch):
    """Removed pkg with in-flight sync → stop_command called, killed_inflight set."""
    # Mark pkg-one as in-flight via package status.
    pkg_one = mirror.packages.get("pkg-one")
    pkg_one.set_status("SYNC")

    stop_calls: list[str] = []

    def _fake_stop_command(job_id: str):
        stop_calls.append(job_id)
        # Simulate job finishing: transition package to ACTIVE so the poll loop exits.
        p = mirror.packages.get(job_id)
        if p is not None:
            p.set_status("ACTIVE")
        return {"status": "stopped"}

    def _fake_get_progress(job_id: str):
        pass

    monkeypatch.setattr("mirror.socket.worker.stop_command", _fake_stop_command, raising=False)
    monkeypatch.setattr("mirror.socket.worker.get_progress", _fake_get_progress, raising=False)

    # Write config WITHOUT pkg-one.
    _write_config(reload_env, {})

    result = mirror.config._perform_reload()

    assert result["status"] == "ok"
    assert "pkg-one" in stop_calls
    assert "pkg-one" in result.get("killed_inflight", [])
    assert result.get("killed_timeout", []) == []


# ---------------------------------------------------------------------------
# Test 8: in-flight kill timeout
# ---------------------------------------------------------------------------


def test_perform_reload_kills_inflight_timeout(reload_env, monkeypatch):
    """stop_command called but sync never clears → pkg appears in killed_timeout."""
    # Mark pkg-one as in-flight via package status.
    pkg_one = mirror.packages.get("pkg-one")
    pkg_one.set_status("SYNC")

    stop_calls: list[str] = []

    def _fake_stop_command(job_id: str):
        stop_calls.append(job_id)
        # Intentionally do NOT clear status to simulate stuck job.
        return {"status": "stopped"}

    def _fake_get_progress(job_id: str):
        pass  # Never changes package status.

    monkeypatch.setattr("mirror.socket.worker.stop_command", _fake_stop_command, raising=False)
    monkeypatch.setattr("mirror.socket.worker.get_progress", _fake_get_progress, raising=False)

    clock = MagicMock(time=time.time)
    clock.monotonic.side_effect = [0.0, 0.0, 9.99, 10.0]
    monkeypatch.setattr(mirror.config, "time", clock)

    _write_config(reload_env, {})

    result = mirror.config._perform_reload()

    assert "pkg-one" in stop_calls
    assert "pkg-one" in result.get("killed_timeout", [])
    assert clock.sleep.call_count == 2
    clock.sleep.assert_called_with(0.1)


def test_load_and_reload_apply_stat_extensions(reload_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    def extend(package: mirror.structure.Package) -> dict:
        return {"source": package.settings.src}

    def transform(payload: dict) -> dict:
        payload["count"] = len(payload["packages"])
        return payload

    monkeypatch.setattr(mirror.plugin, "_status_stat_hooks", [("sample", extend)])
    monkeypatch.setattr(mirror.plugin, "_stat_transform_owner", ("sample", transform))
    mirror.config.load(reload_env["config_path"])
    for src in ("rsync://src/a", "rsync://src/b"):
        if src.endswith("/b"):
            _write_config(reload_env, {"pkg-one": _make_pkg_entry("pkg-one", src=src)})
            assert mirror.config.reload()["status"] == "ok"
        saved = json.loads(reload_env["stat_path"].read_text())
        assert saved["count"] == 1
        info = saved["packages"]["pkg-one"]["status"]["statusinfo"]
        assert info["plugins"]["sample"] == {"source": src}


@pytest.mark.parametrize("failure", ["raise", "invalid_type", "not_serializable"])
def test_failed_transforms_preserve_state_across_restart(reload_env: dict, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """Failed in-place edits must not reach either persisted status file."""
    def transform(payload: dict) -> dict | None:
        if "packages" in payload:
            payload["packages"].pop("pkg-one")
        else:
            payload["lists"].clear()
        if failure == "raise":
            raise ValueError("failed after mutation")
        if failure == "invalid_type":
            return None
        return {"path": Path("invalid")}

    monkeypatch.setattr(mirror.plugin, "_stat_transform_owner", ("broken", transform))
    monkeypatch.setattr(mirror.plugin, "_web_status_transform_owner", ("broken", transform))
    monkeypatch.setattr(mirror, "status", {}, raising=False)
    package = mirror.packages["pkg-one"]
    package.status = "ERROR"
    package.statusinfo.errorcount = 7
    package.lastsync = 1234

    assert mirror.config.reload()["status"] == "ok"
    published = json.loads(reload_env["status_path"].read_text())
    assert published["lists"] == ["pkg-one"]
    assert published["pkg-one"]["errorcount"] == 7
    assert mirror.status == published

    mirror.config.load(reload_env["config_path"])
    restored = mirror.packages["pkg-one"]
    assert restored.status == "ERROR"
    assert restored.statusinfo.errorcount == 7
    assert restored.lastsync == 1234
    saved = json.loads(reload_env["stat_path"].read_text())
    assert saved["packages"]["pkg-one"]["status"]["statusinfo"]["errorcount"] == 7


def test_invalid_extension_does_not_block_startup_or_sibling_fields(reload_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    def invalid(package: mirror.structure.Package) -> dict:
        return {"nested": [Path(package.settings.dst)]}

    def valid(package: mirror.structure.Package) -> dict:
        return {"source": package.settings.src}

    hooks = [("broken", invalid), ("sample", valid)]
    monkeypatch.setattr(mirror.plugin, "_status_stat_hooks", hooks)
    monkeypatch.setattr(mirror.plugin, "_status_web_hooks", hooks)
    monkeypatch.setattr(mirror, "status", {}, raising=False)
    mirror.config.load(reload_env["config_path"])

    saved = json.loads(reload_env["stat_path"].read_text())
    published = json.loads(reload_env["status_path"].read_text())
    expected = {"sample": {"source": "rsync://src/a"}}
    assert saved["packages"]["pkg-one"]["status"]["statusinfo"]["plugins"] == expected
    assert published["pkg-one"]["plugins"] == expected
    assert any("broken" in str(call) for call in mirror.log.warning.call_args_list)


def test_equivalent_duration_and_omitted_defaults_are_unchanged(reload_env: dict) -> None:
    package = _make_pkg_entry("pkg-one", syncrate="PT60M")
    del package["settings"]["options"]
    _write_config(reload_env, {"pkg-one": package})
    assert mirror.config.reload()["modified"] == []


def test_reload_does_not_claim_already_finished_job_was_stopped(reload_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    package = mirror.packages.get("pkg-one")
    package.status = "SYNC"

    def finish_during_stop(job_id: str) -> dict:
        package.status = "ACTIVE"
        return {"status": "not_found"}

    monkeypatch.setattr("mirror.socket.worker.stop_command", finish_during_stop)
    _write_config(reload_env, {})
    result = mirror.config.reload()
    assert result["killed_inflight"] == []
    assert "not_found" in " ".join(result["warnings"])


@pytest.mark.parametrize("success, restore, restart", [
    (True, False, False), (False, False, False), (True, True, False), (True, False, True),
])
def test_remove_during_preparation_waits_for_completion(reload_env, monkeypatch, success, restore, restart):
    from threading import Event, Thread

    import mirror.socket.worker

    entered, release = Event(), Event()
    threads = []

    def execute(*args):
        entered.set()
        assert release.wait(5)

    def make_thread(**kwargs):
        threads.append(Thread(**kwargs))
        return threads[-1]

    record = MagicMock(execute=execute)
    stop = MagicMock()
    monkeypatch.setattr(mirror.socket.worker, "stop_command", stop)
    monkeypatch.setattr(mirror.sync, "Thread", make_thread)
    monkeypatch.setattr(mirror.plugin, "get_record", lambda method: record)
    monkeypatch.setattr(mirror.logger, "create_logger", MagicMock())
    monkeypatch.setattr(mirror.logger, "get_log_path", lambda logger: None)
    monkeypatch.setattr(mirror.logger, "get", MagicMock())
    monkeypatch.setattr(mirror.logger, "close_logger", lambda logger: None)
    monkeypatch.setattr(mirror.event, "post_event", lambda *args, **kwargs: None)
    pkg = mirror.packages.get("pkg-one")
    mirror.sync.start(pkg)
    try:
        assert entered.wait(5)
        _write_config(reload_env, {})
        result = mirror.config.reload()
        assert any("removal deferred" in warning for warning in result["warnings"])
        assert mirror.packages.get(pkg.pkgid) is pkg
        assert pkg.pkgid in json.loads(reload_env["stat_path"].read_text())["packages"]
    finally:
        release.set()
        threads[0].join(5)
    assert not mirror.sync.is_preparing(pkg.pkgid)
    if restore:
        _write_config(reload_env, reload_env["initial_pkgs"])
    assert mirror.config.reload()["status"] == "ok"
    stop.assert_not_called()
    if restart:
        mirror.config.load(reload_env["config_path"])
        assert mirror.packages.get(pkg.pkgid).is_disabled()
        assert pkg.settings.src not in reload_env["stat_path"].read_text()
    assert mirror.packages.get(pkg.pkgid).is_syncing()
    mirror.sync.on_sync_done(pkg.pkgid, success, 0 if success else 1)
    record.on_sync_done.assert_called_once()
    mirror.config._on_package_status_update()
    assert (pkg.pkgid in mirror.packages) == restore
    assert (pkg.pkgid in mirror.status["lists"]) == restore
    assert (pkg.pkgid in json.loads(reload_env["stat_path"].read_text())["packages"]) == restore


@pytest.mark.parametrize("scenario", ["reload", "restart", "cancel"])
def test_method_change_waits_for_original_completion_hook(reload_env, monkeypatch, scenario):
    monkeypatch.setattr(mirror.event, "post_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(mirror.logger, "get", MagicMock())
    monkeypatch.setattr(mirror.logger, "close_logger", lambda logger: None)
    pkg = mirror.packages.get("pkg-one")
    pkg.synctype = "ftpsync"
    pkg.set_status("SYNC")
    result = mirror.config.reload()
    assert any("synctype change deferred" in w for w in result["warnings"])
    assert mirror.packages.get(pkg.pkgid) is pkg
    assert mirror.status[pkg.pkgid]["synctype"] == "ftpsync"
    if scenario == "restart":
        mirror.config.load(reload_env["config_path"])
    elif scenario == "cancel":
        entry = dict(_make_pkg_entry(pkg.pkgid), synctype="ftpsync")
        _write_config(reload_env, {pkg.pkgid: entry})
        assert mirror.config.reload()["status"] == "ok"
    else:
        assert mirror.config.reload()["status"] == "ok"

    records = {"ftpsync": MagicMock(), "rsync": MagicMock()}
    monkeypatch.setattr(mirror.plugin, "get_record", records.get)
    mirror.sync.on_sync_done(pkg.pkgid, True, 0)
    records["ftpsync"].on_sync_done.assert_called_once()
    records["rsync"].on_sync_done.assert_not_called()
    completed = mirror.packages.get(pkg.pkgid)
    assert completed.synctype == ("ftpsync" if scenario == "cancel" else "rsync")
    assert completed.status == "ACTIVE"
    assert completed.lastsync > 0
    mirror.config._on_package_status_update()
    assert mirror.status[pkg.pkgid]["synctype"] == completed.synctype
    assert "running_synctype" not in reload_env["stat_path"].read_text()


def test_reload_preserves_downstream_transfer_state(reload_env):
    package = mirror.packages.get("pkg-one")
    package.statusinfo.delivery["targets"] = {"peer": {"transfer": "pending"}}
    _write_config(reload_env, {})
    result = mirror.config._perform_reload()
    assert result["status"] == "error"
    assert "drain transfers" in result["error"]
    assert mirror.packages.get("pkg-one") is package
