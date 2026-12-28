"""Tests for JSON-corruption guards in mirror/config/__init__.py."""
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import mirror
import mirror.config
import mirror.structure
import mirror.sync


# ---------------------------------------------------------------------------
# Shared fixture that resets global state between tests
# ---------------------------------------------------------------------------

@pytest.fixture()
def corruption_env(
    tmp_path,
    monkeypatch,
    reload_config_factory,
    reload_package_factory,
):
    """Set up file paths and reset mirror globals before each test."""
    config_path = tmp_path / "config.json"
    stat_path = tmp_path / "stat.json"
    status_path = tmp_path / "status.json"
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mirror.config, "CONFIG_PATH", config_path, raising=False)
    monkeypatch.setattr(mirror.config, "STAT_DATA_PATH", stat_path, raising=False)
    monkeypatch.setattr(mirror.config, "STATUS_PATH", status_path, raising=False)
    monkeypatch.setattr(mirror.config, "SOCKET_PATH", str(tmp_path / "mirror.sock"), raising=False)
    monkeypatch.setattr(mirror, "log", MagicMock(), raising=False)

    yield {
        "tmp_path": tmp_path,
        "config_path": config_path,
        "stat_path": stat_path,
        "status_path": status_path,
        "valid_config": lambda: reload_config_factory(tmp_path),
        "make_package": reload_package_factory,
    }


# ---------------------------------------------------------------------------
# Test 1: corrupt config.json raises ValueError
# ---------------------------------------------------------------------------

def test_load_raises_on_corrupt_config_json(corruption_env):
    """mirror.config.load() must raise ValueError when config.json is not valid JSON."""
    config_path: Path = corruption_env["config_path"]
    stat_path: Path = corruption_env["stat_path"]
    status_path: Path = corruption_env["status_path"]

    config_path.write_text("{")
    stat_path.write_text(json.dumps({"packages": {}}))
    status_path.write_text(json.dumps({}))

    with pytest.raises(ValueError) as exc_info:
        mirror.config.load(config_path)

    assert str(config_path) in str(exc_info.value)


# ---------------------------------------------------------------------------
# Test 2: corrupt stat.json raises RuntimeError on load
# ---------------------------------------------------------------------------

def test_load_raises_on_corrupt_stat_json(corruption_env):
    """mirror.config.load() must raise RuntimeError when stat.json contains garbage."""
    config_path: Path = corruption_env["config_path"]
    stat_path: Path = corruption_env["stat_path"]
    status_path: Path = corruption_env["status_path"]

    config_path.write_text(json.dumps(corruption_env["valid_config"]()))
    stat_path.write_text("{garbage}")
    status_path.write_text(json.dumps({}))

    with pytest.raises(RuntimeError) as exc_info:
        mirror.config.load(config_path)

    assert str(stat_path) in str(exc_info.value)


# ---------------------------------------------------------------------------
# Test 3: zero-byte stat.json also raises RuntimeError
# ---------------------------------------------------------------------------

def test_load_empty_stat_treated_as_corrupt(corruption_env):
    """A zero-byte stat.json must raise RuntimeError, not silently produce empty data."""
    config_path: Path = corruption_env["config_path"]
    stat_path: Path = corruption_env["stat_path"]
    status_path: Path = corruption_env["status_path"]

    config_path.write_text(json.dumps(corruption_env["valid_config"]()))
    stat_path.write_bytes(b"")
    status_path.write_text(json.dumps({}))

    with pytest.raises(RuntimeError) as exc_info:
        mirror.config.load(config_path)

    assert str(stat_path) in str(exc_info.value)


@pytest.mark.parametrize("previous", ["{not_json", '{"lists":["old"],"old":{}}'])
def test_startup_rebuilds_web_status(corruption_env: dict, previous: str) -> None:
    config = corruption_env["valid_config"]()
    config["packages"]["pkg-alpha"]["settings"]["hidden"] = True
    path = corruption_env["config_path"]
    path.write_text(json.dumps(config))
    status = corruption_env["status_path"]
    status.write_text(previous)

    mirror.config.load(path)

    assert mirror.status == json.loads(status.read_text())
    assert mirror.status["lists"] == []
    assert "old" not in mirror.status
    assert "pkg-alpha" not in mirror.status


# ---------------------------------------------------------------------------
# Test 5: _perform_reload returns error dict when stat.json is corrupt
# ---------------------------------------------------------------------------

def test_validate_candidate_packages_raises_on_corrupt_stat(corruption_env, monkeypatch):
    """_perform_reload must return {status: error} when stat.json becomes corrupt mid-run."""
    config_path: Path = corruption_env["config_path"]
    stat_path: Path = corruption_env["stat_path"]
    status_path: Path = corruption_env["status_path"]
    tmp_path: Path = corruption_env["tmp_path"]

    cfg = corruption_env["valid_config"]()
    config_path.write_text(json.dumps(cfg))
    stat_path.write_text(json.dumps({"packages": {}}))
    status_path.write_text(json.dumps({}))

    mirror.config.load(config_path)

    # Set up in-memory state the same way val_env does in the reload tests.
    monkeypatch.setattr(mirror.config, "CONFIG_PATH", config_path, raising=False)
    monkeypatch.setattr(mirror.config, "STAT_DATA_PATH", stat_path, raising=False)
    monkeypatch.setattr(mirror.config, "STATUS_PATH", status_path, raising=False)
    monkeypatch.setattr(mirror.config, "SOCKET_PATH", str(tmp_path / "mirror.sock"), raising=False)

    mirror.conf = mirror.structure.Config.load_from_dict(cfg)
    mirror.packages = mirror.structure.Packages(
        {
            "pkg-alpha": {
                **corruption_env["make_package"]("pkg-alpha"),
                "status": {"status": "UNKNOWN", "statusinfo": {"errorcount": 0}},
            }
        }
    )

    with mirror.sync._start_lock:
        mirror.sync._extra_args.clear()
        mirror.sync._watchdog_fired.clear()

    # Corrupt stat.json after initial load.
    stat_path.write_bytes(b"")

    result = mirror.config._perform_reload()

    assert result["status"] == "error"
    assert str(stat_path) in result.get("error", "")


@pytest.mark.parametrize("invalid_field", ["id", "synctype"])
def test_invalid_startup_preserves_previous_state(corruption_env: dict, invalid_field: str) -> None:
    config = corruption_env["valid_config"]()
    path = corruption_env["config_path"]
    path.write_text(json.dumps(config))
    mirror.config.load(path)
    original_conf = mirror.conf
    original_packages = mirror.packages
    previous = corruption_env["stat_path"].read_bytes()
    original_methods = mirror.sync.methods.copy()
    original_plugin = mirror.plugin.get_record("local")
    original_socket = mirror.config.SOCKET_PATH

    replacement = corruption_env["make_package"]("replacement")
    replacement[invalid_field] = "invalid"
    config["packages"] = {"replacement": replacement}
    config["settings"]["plugins"] = {"local": {"enabled": False}}
    config["settings"]["socket_path"] = "/tmp/candidate"
    config["settings"]["statusfile"] = str(path.with_name("candidate-status.json"))
    candidate = path.with_name("candidate.json")
    candidate.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        mirror.config.load(candidate)

    assert corruption_env["stat_path"].read_bytes() == previous
    assert mirror.conf is original_conf
    assert mirror.packages is original_packages
    assert mirror.config.CONFIG_PATH == path
    assert mirror.config.STAT_DATA_PATH == corruption_env["stat_path"]
    assert mirror.config.STATUS_PATH == corruption_env["status_path"]
    assert mirror.config.SOCKET_PATH == original_socket
    assert mirror.sync.methods == original_methods
    assert mirror.plugin.get_record("local") is original_plugin


def test_missing_packages_preserves_stat(corruption_env: dict) -> None:
    config = corruption_env["valid_config"]()
    del config["packages"]
    path = corruption_env["config_path"]
    path.write_text(json.dumps(config))
    stat = corruption_env["stat_path"]
    previous = '{"packages":{"existing":{"lastsync":123}}}'
    stat.write_text(previous)
    with pytest.raises(ValueError, match="packages"):
        mirror.config.load(path)
    assert stat.read_text() == previous


@pytest.mark.parametrize(("setting", "target"), [
    ("statfile", "config_path"), ("statusfile", "config_path"), ("statusfile", "stat_path"),
])
def test_reject_state_path_aliases(corruption_env: dict, setting: str, target: str) -> None:
    config = corruption_env["valid_config"]()
    path = corruption_env["config_path"]
    alias = path.with_name("alias")
    alias.symlink_to(corruption_env[target])
    config["settings"][setting] = str(alias)
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="distinct paths"):
        mirror.config.load(path)
    assert json.loads(path.read_text()) == config
    assert not corruption_env["stat_path"].exists()
    assert alias.is_symlink()


@pytest.mark.parametrize("duplicate", ['"packages": {},', '"extra": {"uid": 1, "uid": 2},'])
def test_duplicate_config_keys_leave_runtime_and_stat_intact(corruption_env, duplicate):
    path = corruption_env["config_path"]
    original = json.dumps(corruption_env["valid_config"]())
    path.write_text(original)
    mirror.config.load(path)
    packages = mirror.packages
    state = corruption_env["stat_path"].read_bytes()
    path.write_text("{" + duplicate + original[1:])

    with pytest.raises(ValueError, match="Duplicate config key"):
        mirror.config.load(path)
    result = mirror.config.reload()
    assert result["status"] == "error"
    assert "Duplicate config key" in result["error"]
    assert mirror.packages is packages
    assert corruption_env["stat_path"].read_bytes() == state


@pytest.mark.parametrize("override", [
    {"level": "BADLEVEL"},
    {"format": "%(unknown_field)s"},
    {"fileformat": {"base": "/tmp", "folder": ""}},
])
def test_invalid_logger_preserves_state_on_startup(corruption_env, override):
    config = corruption_env["valid_config"]()
    path = corruption_env["config_path"]
    path.write_text(json.dumps(config))
    mirror.config.load(path)
    original_conf, packages = mirror.conf, mirror.packages
    state = corruption_env["stat_path"].read_bytes()

    config["packages"].clear()
    config["settings"]["logger"].update(override)
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="logger"):
        mirror.config.load(path)

    assert mirror.conf is original_conf
    assert mirror.packages is packages
    assert corruption_env["stat_path"].read_bytes() == state


@pytest.mark.parametrize("root", [None, [], 42, True, "settings"])
def test_non_object_config_preserves_state_on_load_and_reload(corruption_env, root):
    path = corruption_env["config_path"]
    path.write_text(json.dumps(corruption_env["valid_config"]()))
    mirror.config.load(path)
    conf, packages = mirror.conf, mirror.packages
    state = corruption_env["stat_path"].read_bytes()
    path.write_text(json.dumps(root))

    with pytest.raises(ValueError, match="JSON object"):
        mirror.config.load(path)
    result = mirror.config.reload()
    assert result["status"] == "error"
    assert "JSON object" in result["error"]
    assert mirror.conf is conf
    assert mirror.packages is packages
    assert corruption_env["stat_path"].read_bytes() == state
