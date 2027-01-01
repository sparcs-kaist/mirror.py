"""Load the published example using built-in plugins and real duration conversion."""

import json
from pathlib import Path

import pytest

import mirror
import mirror.config


@pytest.fixture
def setup_example_env(tmp_path, monkeypatch, clean_plugin_registry):
    """Redirect only filesystem paths while preserving the published settings."""
    for name in ("CONFIG_PATH", "STAT_DATA_PATH", "STATUS_PATH", "SOCKET_PATH"):
        monkeypatch.setattr(mirror.config, name, None, raising=False)
    for name in ("conf", "packages"):
        monkeypatch.setattr(mirror, name, None, raising=False)
    content = json.loads((Path(__file__).parents[1] / "config-example.json").read_text())
    settings = content["settings"]
    for key in ("logfolder", "webroot", "statusfile", "statfile"):
        settings[key] = str(tmp_path / Path(settings[key]).name)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(content))
    return path, content


def test_example_config_has_statfile_key():
    """config-example.json must declare statfile (required by config/__init__.py)."""
    p = Path(__file__).parent.parent / "config-example.json"
    cfg = json.loads(p.read_text())
    assert "statfile" in cfg["settings"], "config-example.json missing statfile key"


def test_debmirror_example_separates_main_and_security_archives():
    p = Path(__file__).parent.parent / "config-example.json"
    packages = json.loads(p.read_text())["packages"]
    main = packages["debmirror-debian"]
    security = packages["debmirror-debian-security"]

    assert main["id"] != security["id"]
    assert main["settings"]["dst"] != security["settings"]["dst"]
    assert main["settings"]["src"] == "http://deb.debian.org/debian"
    assert main["settings"]["options"]["dist"] == ["bookworm", "bookworm-updates"]
    assert security["settings"]["src"] == "https://security.debian.org/debian-security"
    assert security["settings"]["options"]["dist"] == "bookworm-security"
    assert "bookworm-security" not in main["settings"]["options"]["dist"]


def test_npm_example_is_safe_and_disabled() -> None:
    p = Path(__file__).parent.parent / "config-example.json"
    config = json.loads(p.read_text())
    package = config["packages"]["npm"]

    assert package["disabled"] is True
    assert package["syncrate"] == "PT1H"
    assert package["href"] == "/npm"
    assert package["settings"] == {
        "hidden": False,
        "src": "https://registry.npmjs.org",
        "dst": "/srv/mirror/npm",
        "options": {"concurrency": 16, "scan_interval": "P7D"},
    }


def test_load_config_example(setup_example_env):
    """
    Tests if config-example.json is loaded correctly based on its content.
    """
    config_path, expected_content = setup_example_env

    # Execute config load
    mirror.config.load(config_path)

    # 1. Verify basic settings
    assert mirror.conf.name == expected_content['mirrorname']
    assert mirror.conf.hostname == expected_content['hostname']
    assert str(mirror.conf.logfolder) == expected_content['settings']['logfolder']

    # 2. Verify package loading
    loaded_packages = mirror.packages.keys()
    expected_packages = expected_content['packages'].keys()

    # Check if all packages are loaded
    for pkg_id in expected_packages:
        assert pkg_id in loaded_packages

    # 3. Verify individual package attributes

    # - Geoul (synctype: local, syncrate: "")
    geoul = mirror.packages.geoul
    assert geoul.name == "Geoul"
    assert geoul.synctype == "local"
    assert geoul.syncrate == 0

    # - Debian (synctype: ftpsync, syncrate: "PUSH")
    debian = mirror.packages.debian
    assert debian.name == "Debian"
    assert debian.synctype == "ftpsync"
    assert debian.syncrate == -1

    # - Rocky Linux (synctype: rsync, syncrate: "PT10M")
    rocky = getattr(mirror.packages, 'rocky-linux')
    assert rocky.name == "Rocky Linux"
    assert rocky.synctype == "rsync"
    assert rocky.syncrate == 600
    assert rocky.settings.src == "rsync://msync.rockylinux.org/rocky-linux"


def test_config_roundtrip(setup_example_env):
    """Every published package field must survive conversion to stat format."""
    path, content = setup_example_env
    mirror.config.load(path)
    exported = mirror.packages.to_dict()
    assert exported.keys() == content["packages"].keys()
    for pkg_id, original in content["packages"].items():
        expected = {"disabled": False, **original}
        actual = {
            key: value for key, value in exported[pkg_id].items()
            if key not in {"status", "lastsync", "timestamp"}
        }
        assert actual == expected, pkg_id


@pytest.mark.parametrize("pkgid", ["debian", "rocky-linux"])
def test_example_uses_supported_account_option(setup_example_env, pkgid: str) -> None:
    _, config = setup_example_env
    options = config["packages"][pkgid]["settings"]["options"]
    assert "user" in options
    assert "username" not in options
