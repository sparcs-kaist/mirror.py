import json
from pathlib import Path

import pytest

import mirror
from mirror.structure import Config, Package, PackageSettings


def test_delivery_is_private_and_persistent() -> None:
    package = Package("id", "demo", "ACTIVE", "", "rsync", 60, [], PackageSettings(False, "", ""))
    package.statusinfo.delivery.update(revision=3, targets={"a": {"confirmed": "100"}})
    restored = Package.from_dict(package.to_dict())
    assert restored.statusinfo.delivery == package.statusinfo.delivery
    assert "delivery" not in restored.to_status_dict()["status"]["statusinfo"]


def test_retention_count() -> None:
    config = json.loads((Path(__file__).parents[1] / "config-example.json").read_text())
    assert Config.load_from_dict(config).zfs_snapshot_keep == 3
    config["settings"]["zfs_snapshot_keep"] = 7
    assert Config.load_from_dict(config).to_dict()["settings"]["zfs_snapshot_keep"] == 7
    for invalid in [0, -1, True, "3", None]:
        config["settings"]["zfs_snapshot_keep"] = invalid
        with pytest.raises(mirror.ConfigurationError):
            Config.load_from_dict(config)
