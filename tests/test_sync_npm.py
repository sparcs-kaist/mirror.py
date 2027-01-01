"""npm configuration, delegation and master-owned recovery state."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

import mirror.config
import mirror.event
import mirror.plugin
import mirror.socket.worker
import mirror.sync
from mirror.command.standalone import standalone
from mirror.command.worker_execute import worker_execute_group
from mirror.structure import Config, Package, Packages
from mirror.sync import _npm_checkpoint as channel
from mirror.sync import npm
from mirror.sync._npm_registry import REGISTRY
from mirror.sync._npm_state import Progress, Settings


@pytest.fixture
def npm_config(tmp_path: Path, reload_config_factory: Callable, reload_package_factory: Callable, clean_plugin_registry: None, mock_mirror_log: None, monkeypatch: pytest.MonkeyPatch) -> dict:
    package = reload_package_factory("npm", REGISTRY + "/")
    package.update(synctype="npm", href="/mirrors/npm/")
    package["settings"]["dst"] = str(tmp_path / "npm")
    data = reload_config_factory(tmp_path, {"npm": package, "other": reload_package_factory("other")})
    monkeypatch.setattr(mirror, "packages", Packages(data["packages"]), raising=False)
    monkeypatch.setattr(mirror, "conf", Config.load_from_dict(data), raising=False)
    monkeypatch.setattr(mirror.config, "STAT_DATA_PATH", tmp_path / "stat.json", raising=False)
    monkeypatch.setattr(mirror.config, "STATUS_PATH", tmp_path / "status.json", raising=False)
    monkeypatch.setattr(mirror, "status", {}, raising=False)
    monkeypatch.setattr(mirror.plugin, "_stat_transform_owner", None)
    monkeypatch.setattr(mirror, "STATE_PATH", tmp_path)
    monkeypatch.setattr(channel, "ROOT", tmp_path / "channels")
    monkeypatch.setattr(mirror.sync, "_standalone_mode", False)
    monkeypatch.setattr(mirror.sync, "_standalone_result", {})
    mirror.packages.npm.status = "SYNC"
    return data


@pytest.mark.parametrize(("key", "value"), [
    ("src", "http://registry.npmjs.org"), ("src", REGISTRY + "?x"),
    ("src", "https://user@registry.npmjs.org"), ("src", "https://other.test"),
    ("dst", "/"), ("dst", "/tmp/../bad"), ("dst", "relative"),
    ("hostname", ""), ("hostname", "https://mirror.test"), ("hostname", "user@mirror.test"),
    ("hostname", "mirror.test:443"), ("hostname", "invalid..test"),
    ("href", ""), ("href", "npm/"), ("href", "//host"), ("href", "/npm/../"),
    ("href", "/npm%2f"), ("href", "/a?b"), ("href", "/a#b"),
    ("options", {"public_url": "https://mirror.test/"}), ("options", {"concurrency": True}),
    ("options", {"concurrency": 0}), ("options", {"concurrency": 65}),
    ("options", {"scan_interval": "PUSH"}), ("options", {"scan_interval": "PT0S"}),
    ("options", {"scan_interval": 3600}), ("options", {"scan_interval": "1h"}),
])
def test_reject_unsafe_settings(key: str, value: object) -> None:
    args = dict(src=REGISTRY, dst="/data/npm", hostname="mirror.test", href="/npm", options={})
    args[key] = value
    with pytest.raises(ValueError):
        Settings.parse(**args)


@pytest.mark.parametrize("relative", [".", "..", "child", "../.npm-private", "../.npm-private/staging"])
def test_config_rejects_overlapping_public_and_private_trees(npm_config: dict, relative: str) -> None:
    package = mirror.packages.npm
    mirror.packages.other.settings.dst = f"{package.settings.dst}/{relative}"
    with pytest.raises(ValueError, match="overlaps package 'other'"):
        mirror.config._validate_sync_settings(mirror.packages, mirror.conf.hostname)


def test_invalid_settings_leave_live_config_and_checkpoint_intact(npm_config: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.json"
    monkeypatch.setattr(mirror.config, "CONFIG_PATH", path, raising=False)
    monkeypatch.setattr(mirror.config, "SOCKET_PATH", str(tmp_path / "mirror.sock"), raising=False)
    packages, conf = mirror.packages, mirror.conf
    _start(packages.npm)
    saved = (tmp_path / "stat.json").read_bytes()
    npm_config["packages"]["npm"]["settings"]["options"] = {"concurrency": 0}
    path.write_text(json.dumps(npm_config))

    with pytest.raises(ValueError, match="concurrency"):
        mirror.config._load_from_dict(npm_config, source_path=path, load_plugins=False)
    result = mirror.config._perform_reload()
    assert result["status"] == "error" and "concurrency" in result["error"]
    assert mirror.packages is packages and mirror.conf is conf
    assert (tmp_path / "stat.json").read_bytes() == saved


def test_command_and_delegation_preserve_worker_identity(npm_config: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert "npm" not in worker_execute_group.commands
    package = mirror.packages.npm
    run_dir = tmp_path / "private"
    command = npm.build_command(package, "test.local", 0, run_dir=run_dir)
    assert command == [
        sys.executable, "-m", "mirror.sync._npm_engine", "--run-dir", str(run_dir),
        "--dst", str(tmp_path / "npm"), "--hostname", "test.local", "--href", "/mirrors/npm/",
        "--concurrency", "16", "--scan-interval", "604800",
        "--syncrate", "3600", "--max-runtime", "0", "--mode", "sync",
    ]
    assert not (tmp_path / "npm").exists()
    assert not (tmp_path / "stat.json").exists()
    worker, done = Mock(), Mock()
    monkeypatch.setattr(channel, "create", Mock(return_value=run_dir))
    monkeypatch.setattr(npm, "_watch", Mock())
    monkeypatch.setattr(mirror.socket.worker, "execute_command", worker)
    monkeypatch.setattr(mirror.logger, "get_log_path", lambda _: tmp_path / "job.log")
    monkeypatch.setattr(mirror.sync, "on_sync_done", done)
    npm.execute(package, mirror.log)
    state = package.statusinfo.sync_state["npm"]
    assert state["phase"] == "initial" and state["batch"] == 0
    worker.assert_called_once_with(
        job_id="npm", sync_method="npm", env={}, commandline=command, uid=1000, gid=1000,
        log_path=tmp_path / "job.log",
    )
    done.assert_not_called()
    package.settings.src = "https://example.org"
    npm.execute(package, mirror.log)
    assert worker.call_count == 1
    done.assert_called_once_with("npm", success=False, returncode=None)


def test_failed_initial_checkpoint_blocks_delegation(npm_config: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    worker, done = Mock(), Mock()
    monkeypatch.setattr(mirror.socket.worker, "execute_command", worker)
    monkeypatch.setattr(mirror.sync, "on_sync_done", done)
    monkeypatch.setattr(mirror.config, "save_stat_data", lambda: False)
    npm.execute(mirror.packages.npm, mirror.log)
    assert mirror.packages.npm.statusinfo.sync_state is None
    done.assert_called_once_with("npm", success=False, returncode=None)
    worker.assert_not_called()


def _start(package: Package) -> dict:
    state = npm._start_checkpoint(package, Settings.from_package(package, mirror.conf.hostname))
    return {"run_id": state.run_id, "batch": 1, "state": asdict(replace(state, batch=1))}


def test_restart_recovers_persisted_batch_and_rejects_stale_messages(npm_config: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    package = mirror.packages.npm
    message = _start(package)
    run_id = message["run_id"]
    message["state"].update(initial_seq=12, last_seq=12, last_key="@test/demo")
    npm._save_checkpoint(package, message)
    saved = json.loads((tmp_path / "stat.json").read_text())["packages"]
    assert saved["npm"]["status"]["statusinfo"]["npm"]["batch"] == 1
    assert "npm" not in saved["other"]["status"]["statusinfo"]
    merged = mirror.config._merge_package_config_with_stat(npm_config["packages"]["npm"], saved["npm"])
    mirror.packages = Packages({"npm": merged})
    active = mirror.packages.npm
    assert active.statusinfo.sync_state["npm"]["last_key"] == "@test/demo"
    assert "npm" not in active.to_status_dict()["status"]["statusinfo"]
    mirror.config.generate_and_save_web_status()
    assert run_id not in (tmp_path / "status.json").read_text()
    with monkeypatch.context() as patch:
        patch.setattr(mirror.config, "save_stat_data", Mock(side_effect=AssertionError("duplicate write")))
        npm._save_checkpoint(active, message)
    with pytest.raises(ValueError, match="Inactive"):
        npm._save_checkpoint(package, message)
    message["state"]["last_key"] = "other"
    with pytest.raises(ValueError, match="Out-of-order"):
        npm._save_checkpoint(active, message)
    with pytest.raises(ValueError, match="Out-of-order"):
        npm._save_checkpoint(active, dict(message, batch=3, state=dict(message["state"], batch=3)))
    mirror.conf.hostname = "new.test"
    with pytest.raises(ValueError, match="Stale"):
        npm._save_checkpoint(active, dict(message, batch=2, state=dict(message["state"], batch=2)))
    next_run = _start(active)
    assert next_run["run_id"] != run_id
    assert next_run["state"]["last_key"] == "@test/demo"
    assert next_run["state"]["scan_phase"] == "rewrite"
    with pytest.raises(ValueError, match="Stale"):
        npm._save_checkpoint(active, message)


def test_failed_write_rolls_back_and_transform_cannot_discard_state(npm_config: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    package = mirror.packages.npm
    message = _start(package)
    message["state"].update(initial_seq=10, last_seq=10)
    previous = deepcopy(package.statusinfo.sync_state["npm"])
    stat = tmp_path / "stat.json"
    contents = stat.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(mirror.config, "_atomic_write_json", Mock(side_effect=OSError("no space")))
        with pytest.raises(OSError, match="persist"):
            npm._save_checkpoint(package, message)
    assert package.statusinfo.sync_state["npm"] == previous
    assert stat.read_bytes() == contents
    monkeypatch.setattr(mirror.plugin, "_stat_transform_owner", ("legacy", lambda _: {"packages": {}}))
    npm._save_checkpoint(package, message)
    assert json.loads(stat.read_text())["packages"]["npm"]["status"]["statusinfo"]["npm"]["last_seq"] == 10
    assert stat.stat().st_mode & 0o777 == 0o600


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.parametrize("outcome", ["pending", "committed", "failed", "unavailable", "reload"])
def test_resume_pending_request(npm_config: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str) -> None:
    package = mirror.packages.npm
    message = _start(package)
    run_id = message["run_id"]
    mirror.conf.uid, mirror.conf.gid = os.geteuid(), os.getegid()
    path = channel.create("npm", npm._saved(package), mirror.conf.uid, mirror.conf.gid)
    request = path / "request" / "pending.json"
    request.write_text(json.dumps(message))
    request.chmod(0o600)
    if outcome == "committed":
        npm._save_checkpoint(package, message)
        monkeypatch.setattr(mirror.config, "save_stat_data", Mock(side_effect=AssertionError("duplicate write")))
    if outcome == "failed":
        monkeypatch.setattr(mirror.config, "save_stat_data", lambda: False)

    def progress(pkgid: str) -> dict:
        if outcome == "reload":
            with mirror.config._reload_state_lock:
                mirror.packages = Packages({"npm": package.to_dict()})
        return {"syncing": True}

    worker = Mock(side_effect=OSError("unavailable") if outcome == "unavailable" else progress)
    monkeypatch.setattr(mirror.socket.worker, "get_progress", worker)
    mirror.event.post_event("MASTER.INIT.PRE", wait=True)
    try:
        monitor = npm._monitors["npm", run_id]
        npm._resume()
        assert npm._monitors["npm", run_id] is monitor
        if outcome == "unavailable":
            _wait_until(lambda: worker.called)
            assert request.exists() and not (path / "ack.json").exists()
            assert npm._saved(package)["batch"] == 0
            worker.side_effect = progress
        _wait_until(lambda: (path / "ack.json").exists())
        assert json.loads((path / "ack.json").read_text()) == {
            "run_id": run_id, "batch": 1, "success": outcome != "failed",
        }
        saved = json.loads((tmp_path / "stat.json").read_text())["packages"]["npm"]
        assert saved["status"]["statusinfo"]["npm"]["batch"] == (0 if outcome == "failed" else 1)
        if outcome == "reload":
            assert mirror.packages.npm is not package
            assert npm._saved(mirror.packages.npm)["batch"] == 1
    finally:
        npm._on_done(mirror.packages.npm, mirror.log, False, 1)
        _wait_until(lambda: ("npm", run_id) not in npm._monitors)
    assert not path.exists()


def test_inactive_method_needs_no_private_state_or_monitor(npm_config: dict) -> None:
    cfg = npm_config["packages"]["other"]
    cfg["status"] = {"status": "SYNC", "statusinfo": {"npm": {"cursor": "private"}, "rsync": {}}}
    mirror.packages = Packages({"other": cfg})
    npm._resume()
    assert mirror.packages.other.statusinfo.sync_state is None
    assert not npm._monitors
    assert not channel.ROOT.exists()


def test_other_methods_load_without_npm_modules(clean_plugin_registry: None) -> None:
    """Exercise normal startup with no npm code available to the interpreter."""
    script = """
import sys
class NoNpm:
    def find_spec(self, fullname, path, target=None):
        if fullname == "mirror.sync.npm" or fullname.startswith("mirror.sync._npm"):
            raise ModuleNotFoundError(fullname)
sys.meta_path.insert(0, NoNpm())
import mirror.sync
from mirror.command.worker_execute import worker_execute_group
from mirror.socket.worker import WorkerServer
assert "npm" not in worker_execute_group.commands
assert "ack_checkpoint" not in WorkerServer("unused")._handlers
print(*sorted(mirror.sync.methods))
"""
    output = subprocess.check_output([sys.executable, "-B", "-c", script], text=True)
    assert output.strip().splitlines()[-1].split() == sorted(set(mirror.sync.methods) - {"npm"})


def test_monitor_cleans_up_after_lost_job(npm_config: dict) -> None:
    package = mirror.packages.npm
    run_id = _start(package)["run_id"]
    mirror.conf.uid, mirror.conf.gid = os.geteuid(), os.getegid()
    path = channel.create("npm", npm._saved(package), mirror.conf.uid, mirror.conf.gid)
    npm._resume()
    assert ("npm", run_id) in npm._monitors
    with mirror.config._reload_state_lock:
        package.status = "ERROR"
    _wait_until(lambda: ("npm", run_id) not in npm._monitors)
    assert not path.exists()


def test_restart_closes_unclaimed_channels_even_when_worker_is_unavailable(npm_config: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    package = mirror.packages.npm
    _start(package)
    mirror.conf.uid, mirror.conf.gid = os.geteuid(), os.getegid()
    active = channel.create("npm", npm._saved(package), mirror.conf.uid, mirror.conf.gid)
    removed = channel.create("removed", npm._saved(package), mirror.conf.uid, mirror.conf.gid)
    (removed / "request" / "pending.json").touch(mode=0o600)
    worker = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr(mirror.socket.worker, "get_progress", worker)
    npm._resume()
    try:
        assert active.exists()
        assert not removed.exists()
        worker.assert_not_called()
    finally:
        npm._on_done(package, mirror.log, True, 0)
        _wait_until(lambda: not active.exists())


def test_progress_resets_on_destination_change_and_validates_untrusted_payload(npm_config: dict, tmp_path: Path) -> None:
    settings = Settings.from_package(mirror.packages.npm, mirror.conf.hostname)
    assert settings.base == "https://test.local/mirrors/npm/"
    state = Progress.start(settings, None)
    state.last_key = "demo"
    state.initial_seq = 10
    state.last_seq = 11
    state.phase = "incremental"
    state.pending["demo"] = {"revision": "", "deleted": True, "paths": ["demo.tgz"]}
    data = asdict(state)
    resumed = Progress.start(settings, data)
    assert resumed.pending == state.pending and resumed.run_id != state.run_id
    reset = Progress.start(replace(settings, dst=tmp_path / "other"), data)
    assert reset.phase == "initial" and reset.last_seq == 0 and reset.pending == {}
    for changes in [
        {"phase": "initial"}, {"last_seq": -1}, {"run_id": ""}, {"scan_cursor": ".."},
        {"retry": {"demo": {}}}, {"new_field": 123},
        {"pending": {"demo": {"revision": "", "deleted": True, "paths": ["../bad.tgz"]}}},
    ]:
        with pytest.raises(ValueError):
            Progress.load({**data, **changes})


@pytest.mark.parametrize("mode", ["verify", "refresh"])
def test_standalone_uses_configured_package_without_writing_daemon_state(npm_config: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    path = tmp_path / "config.json"
    npm_config["packages"]["npm"]["settings"]["options"] = {"concurrency": 3}
    path.write_text(json.dumps(npm_config))
    worker = Mock(return_value=0)
    monkeypatch.setattr("mirror.worker.process.run_foreground", worker)
    result = CliRunner().invoke(standalone, [
        "npm", "--config", str(path), "--id", "npm", "--state-dir", str(tmp_path), "-o", f"mode={mode}",
    ])
    assert result.exit_code == 0, (result.output, result.exception)
    job_id, command, env, uid, gid, *_ = worker.call_args.args
    assert (job_id, env, uid, gid) == ("npm", {}, 1000, 1000)
    assert command[command.index("--href") + 1] == "/mirrors/npm/"
    assert command[command.index("--concurrency") + 1] == "3"
    assert command[-2:] == ["--mode", mode]
    assert mirror.packages.npm.settings.options["mode"] == mode
    assert not (tmp_path / "stat.json").exists()
    assert json.loads(path.read_text()) == npm_config


@pytest.mark.parametrize("args", [
    [], ["--id", "npm"], ["--id", "missing", "-o", "mode=verify"],
    ["--id", "other", "-o", "mode=verify"], ["--id", "npm", "-o", "mode=sync"],
    ["--id", "npm", "--src", REGISTRY], ["--id", "npm", "--dst", "/tmp/unsafe"],
])
def test_standalone_rejects_ambiguous_or_unconfigured_jobs(npm_config: dict, tmp_path: Path, args: list[str]) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(npm_config))
    prefix = ["npm", "--config", str(path), "--state-dir", str(tmp_path)]
    result = CliRunner().invoke(standalone, [*prefix, *args])
    assert result.exit_code == 2, result.exception
