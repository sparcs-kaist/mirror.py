"""CLI contract for requesting a reload from the running master."""

from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from prompt_toolkit.formatted_text import fragment_list_to_text

import mirror
import mirror.socket.master as master
from mirror.command.config import config_group


@pytest.fixture
def rpc(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "RUN_PATH", tmp_path)
    monkeypatch.setattr(
        "mirror.command.config.print_formatted_text", lambda text: print(fragment_list_to_text(text))
    )
    running = MagicMock(return_value=True)
    factory = MagicMock()
    monkeypatch.setattr(master, "is_master_running", running)
    monkeypatch.setattr(master, "MasterClient", factory)
    return running, factory


@pytest.mark.parametrize("source", ["explicit", "metadata", "default"])
def test_reload_socket_priority_and_summary(rpc, tmp_path, source):
    running, factory = rpc
    args = ["reload", "--timeout", "7"]
    expected = str(master._default_master_socket_path())
    if source != "default":
        expected = str(tmp_path / "live.sock")
        (tmp_path / "master.sock.path").write_text(expected + "\n")
    if source == "explicit":
        expected = str(tmp_path / "override.sock")
        args.extend(["--socket", expected])
    client = factory.return_value.__enter__.return_value
    client.reload.return_value = {
        "status": "ok", "added": ["debian"], "warnings": ["restart required"],
    }
    result = CliRunner().invoke(config_group, args)
    assert result.exit_code == 0, result.output
    running.assert_called_once_with(socket_path=expected)
    factory.assert_called_once_with(socket_path=expected)
    client.reload.assert_called_once_with(timeout=7.0)
    assert "added=['debian']" in result.output
    assert "[WARN] restart required" in result.output


@pytest.mark.parametrize("response,message", [
    ({"status": "error", "error": "invalid settings"}, "invalid settings"),
    (None, "non-dict response"),
    (TimeoutError("timed out"), "timed out"),
])
def test_reload_rpc_failure(rpc, response, message):
    _, factory = rpc
    client = factory.return_value.__enter__.return_value
    client.reload.side_effect = [response]
    result = CliRunner().invoke(config_group, ["reload"])
    assert result.exit_code == 1
    assert message in result.output
    assert "[OK]" not in result.output


def test_reload_offline_skips_rpc(rpc):
    running, factory = rpc
    running.return_value = False
    result = CliRunner().invoke(config_group, ["reload"])
    assert result.exit_code == 1
    assert "not running" in result.output
    factory.assert_not_called()
