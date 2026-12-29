"""Unit tests verifying that settings.ftpsync is fully optional in Config.load_from_dict."""

import mirror.structure


def _minimal_config() -> dict:
    """Return the smallest valid config dict that omits settings.ftpsync entirely."""
    return {
        "settings": {
            "logfolder": "/tmp/mirror_logs",
            "webroot": "/tmp/mirror_web",
            "statusfile": "/tmp/mirror_status.json",
            "localtimezone": "UTC",
            "logger": {},
        }
    }


def test_config_ftpsync_defaults_to_empty_strings():
    """Config loads without settings.ftpsync and supplies empty defaults."""
    conf = mirror.structure.Config.load_from_dict(_minimal_config())
    assert conf is not None
    assert conf.ftpsync.maintainer == ""
    assert conf.ftpsync.sponsor == ""
    assert conf.ftpsync.country == ""
    assert conf.ftpsync.location == ""
    assert conf.ftpsync.throughput == ""
    assert conf.ftpsync.include == ""
    assert conf.ftpsync.exclude == ""
