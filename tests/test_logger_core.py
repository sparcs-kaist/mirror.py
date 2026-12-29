import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import mirror
import mirror.logger
from mirror.logger.handler import PromptHandler, apply_configured_owner, compress_file


def _logger_settings(base):
    return {
        "level": "INFO",
        "format": "[%(asctime)s] %(levelname)s # %(message)s",
        "fileformat": {
            "base": str(base),
            "folder": "{year}/{month}",
            "filename": "{day}.log",
            "gzip": False,
        },
    }


def test_validate_logger_settings_accepts_package_defaults_without_mutation(tmp_path):
    settings = _logger_settings(tmp_path)

    mirror.logger.validate_logger_settings(settings)

    assert "packagelevel" not in settings
    assert "packageformat" not in settings
    assert "packagefileformat" not in settings


@pytest.mark.parametrize("key", ["level", "packagelevel"])
def test_validate_logger_settings_rejects_invalid_levels(tmp_path, key):
    settings = _logger_settings(tmp_path)
    settings[key] = "VERBOSE"

    with pytest.raises(ValueError, match=rf"logger\.{key}"):
        mirror.logger.validate_logger_settings(settings)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("format", "%(missing)s"),
        ("packageformat", "[{unknown}] %(message)s"),
    ],
)
def test_validate_logger_settings_rejects_invalid_formatters(tmp_path, key, value):
    settings = _logger_settings(tmp_path)
    settings[key] = value

    with pytest.raises(ValueError, match=rf"logger\.{key}"):
        mirror.logger.validate_logger_settings(settings)


def test_validate_logger_settings_rejects_missing_fileformat_key(tmp_path):
    settings = _logger_settings(tmp_path)
    del settings["fileformat"]["filename"]

    with pytest.raises(ValueError, match=r"logger\.fileformat\.filename is required"):
        mirror.logger.validate_logger_settings(settings)


def test_validate_logger_settings_rejects_invalid_package_file_template(tmp_path):
    settings = _logger_settings(tmp_path)
    settings["packagefileformat"] = {
        "base": str(tmp_path / "packages"),
        "folder": "{year}",
        "filename": "{unknown}.log",
    }

    with pytest.raises(ValueError, match=r"logger\.packagefileformat\.filename"):
        mirror.logger.validate_logger_settings(settings)


def test_setup_logger_validates_before_creating_log_files(tmp_path, monkeypatch):
    log_base = tmp_path / "logs"
    settings = _logger_settings(log_base)
    settings["fileformat"]["folder"] = "{unknown}"
    monkeypatch.setattr(
        mirror,
        "conf",
        SimpleNamespace(logger=settings),
        raising=False,
    )

    with pytest.raises(ValueError, match=r"logger\.fileformat\.folder"):
        mirror.logger.setup_logger()

    assert not log_base.exists()


def test_create_logger_replaces_existing_package_handlers(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "debug", False, raising=False)
    monkeypatch.setattr(
        mirror,
        "conf",
        SimpleNamespace(
            logger={
                "packageformat": "[%(asctime)s][{package}] %(levelname)s # %(message)s",
                "packagelevel": "INFO",
                "packagefileformat": {
                    "base": str(tmp_path),
                    "folder": "{year}",
                    "filename": "{packageid}.{microsecond}.log",
                    "gzip": False,
                },
            },
            uid=1000,
            gid=1000,
        ),
        raising=False,
    )

    first = mirror.logger.create_logger("pkg", 1000.0)
    second = mirror.logger.create_logger("pkg", 1001.0)

    assert first is second
    assert sum(isinstance(handler, PromptHandler) for handler in second.handlers) == 1
    assert sum(isinstance(handler, logging.FileHandler) for handler in second.handlers) == 1
    assert len(second.handlers) == 2

    monkeypatch.setattr(second, "level", logging.INFO)
    with patch.object(logging.getLogger("mirror").handlers[0], "emit") as parent_emit:
        second.info("Package log stays local")
    parent_emit.assert_not_called()
    assert "Package log stays local" in mirror.logger.get_log_path(second).read_text()

    mirror.logger.close_logger(second, compress=False)


def test_apply_configured_owner_chowns_when_root(tmp_path, monkeypatch):
    path = tmp_path / "owned.log"
    path.write_text("x")
    monkeypatch.setattr(mirror, "conf", SimpleNamespace(uid=123, gid=456), raising=False)

    with patch("mirror.logger.handler.os.geteuid", return_value=0), \
         patch("mirror.logger.handler.os.chown") as chown_mock:
        apply_configured_owner(path)

    chown_mock.assert_called_once_with(path, 123, 456, follow_symlinks=False)


def test_apply_configured_owner_skips_when_not_root(tmp_path, monkeypatch):
    path = tmp_path / "owned.log"
    path.write_text("x")
    monkeypatch.setattr(mirror, "conf", SimpleNamespace(uid=123, gid=456), raising=False)

    with patch("mirror.logger.handler.os.geteuid", return_value=999), \
         patch("mirror.logger.handler.os.getegid", return_value=999), \
         patch("mirror.logger.handler.os.chown") as chown_mock:
        apply_configured_owner(path)

    chown_mock.assert_not_called()


def test_compress_file_applies_configured_owner_to_gzip(tmp_path, monkeypatch):
    path = tmp_path / "session.log"
    path.write_text("log")
    monkeypatch.setattr(mirror, "conf", SimpleNamespace(uid=123, gid=456), raising=False)

    with patch("mirror.logger.handler.os.geteuid", return_value=0), \
         patch("mirror.logger.handler.os.chown") as chown_mock:
        gzip_path = compress_file(path)

    assert gzip_path == tmp_path / "session.log.gz"
    assert gzip_path.exists()
    chown_mock.assert_called_with(gzip_path, 123, 456, follow_symlinks=False)


def test_create_logger_applies_configured_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "debug", False, raising=False)
    monkeypatch.setattr(
        mirror,
        "conf",
        SimpleNamespace(
            logger={
                "packageformat": "[%(asctime)s][{package}] %(levelname)s # %(message)s",
                "packagelevel": "INFO",
                "packagefileformat": {
                    "base": str(tmp_path),
                    "folder": "{year}",
                    "filename": "{packageid}.log",
                    "gzip": False,
                },
            },
            uid=123,
            gid=456,
        ),
        raising=False,
    )

    with patch("mirror.logger.handler.os.geteuid", return_value=0), \
         patch("mirror.logger.handler.os.chown") as chown_mock:
        pkg_logger = mirror.logger.create_logger("pkg-owner", 1000.0)

    try:
        paths = [call.args[0] for call in chown_mock.call_args_list]
        assert tmp_path.resolve() in paths
        assert tmp_path.resolve() / "1970" in paths
        assert tmp_path.resolve() / "1970" / "pkg-owner.log" in paths
    finally:
        mirror.logger.close_logger(pkg_logger, compress=False)
