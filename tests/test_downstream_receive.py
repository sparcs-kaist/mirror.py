"""Tests for the restricted downstream receiver."""

import base64
import io
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from mirror.__main__ import main
from mirror.downstream.receive import (
    ReceiveError,
    decode_request,
    encode_request,
    handle_request,
    load_upstream_package,
    published_replica,
    query_zfs_state,
    receive,
)


def write_configs(tmp_path: Path, package: dict | None = None) -> Path:
    """Write a minimal main and upstream configuration."""
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"settings": {"statfile": str(tmp_path / "stat.json")}}))
    (tmp_path / "upstreams.json").write_text(
        json.dumps({"origin": {"packages": {"debian": package or {"method": "push"}}}})
    )
    return config


def test_encode_decode_request_round_trip() -> None:
    """Protocol envelopes round-trip without shell quoting."""
    request = {"op": "zfs_state", "package": "debian", "method": "zfs"}

    assert decode_request(encode_request(request)) == request


@pytest.mark.parametrize(
    "command",
    [None, "", "rsync value", "mirrorpy bad$value", "mirrorpy a b"],
)
def test_decode_request_rejects_untrusted_command(command: str | None) -> None:
    """Only one bounded Mirror.py request token is accepted."""
    with pytest.raises(ReceiveError):
        decode_request(command)


def test_decode_request_rejects_unknown_fields() -> None:
    """The request cannot smuggle paths or command arguments."""
    raw = base64.urlsafe_b64encode(json.dumps({"op": "hello", "command": "id"}).encode()).decode().rstrip("=")

    with pytest.raises(ReceiveError, match="unknown request fields"):
        decode_request(f"mirrorpy {raw}")


def test_load_zfs_ftpsync_package(tmp_path: Path) -> None:
    """Dataset selection comes only from local upstream configuration."""
    config = write_configs(
        tmp_path,
        {
            "method": "zfs-ftpsync",
            "dataset": "tank/incoming/debian",
            "trace_dataset": "tank/trace/debian",
            "publication_root": str(tmp_path / "published"),
            "staging_root": str(tmp_path / "staging"),
            "trace_identity": {
                "mirror_name": "mirror.example",
                "hostname": "mirror.example",
                "upstream": "origin.example",
            },
        },
    )

    package = load_upstream_package(config, "origin", "debian")

    assert package.dataset == "tank/incoming/debian"
    assert package.trace_dataset == "tank/trace/debian"


def test_load_package_rejects_unknown_settings(tmp_path: Path) -> None:
    """Remote-command-like settings are rejected during authorization."""
    config = write_configs(
        tmp_path,
        {
            "method": "zfs", "dataset": "tank/debian",
            "publication_root": str(tmp_path / "published"),
            "staging_root": str(tmp_path / "staging"), "command": "id",
        },
    )

    with pytest.raises(ReceiveError, match="unknown package settings"):
        load_upstream_package(config, "origin", "debian")


def test_load_package_rejects_overlapping_datasets(tmp_path: Path) -> None:
    """Two remote writers cannot be authorized for the same dataset."""
    config = write_configs(
        tmp_path,
        {
            "method": "zfs", "dataset": "tank/debian",
            "publication_root": str(tmp_path / "published"), "staging_root": str(tmp_path / "staging"),
        },
    )
    raw = json.loads((tmp_path / "upstreams.json").read_text())
    raw["other"] = {"packages": {"debian": raw["origin"]["packages"]["debian"]}}
    (tmp_path / "upstreams.json").write_text(json.dumps(raw))

    with pytest.raises(ReceiveError, match="assigned to both"):
        load_upstream_package(config, "origin", "debian")


def test_handle_push_uses_local_package(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An authorized push delegates the configured package to the master."""
    config = write_configs(tmp_path)
    push_sync = Mock(return_value={"package_id": "debian", "status": "started"})
    monkeypatch.setattr("mirror.downstream.receive.mirror.socket.master.push_sync", push_sync)
    monkeypatch.setattr("mirror.downstream.receive._resolve_master_socket", lambda _: Path("/run/master.sock"))

    result = handle_request("origin", config, {"op": "push", "package": "debian"}, io.BytesIO())

    assert result["status"] == "started"
    push_sync.assert_called_once_with("debian", socket_path=Path("/run/master.sock"))


def test_query_zfs_state_reports_resume_and_snapshots() -> None:
    """State discovery returns the receive token and latest snapshot GUIDs."""
    exists_result = Mock(returncode=0, stdout=b"tank/debian\n", stderr=b"")
    get_result = Mock(
        returncode=0, stdout=b"guid\t10\nreceive_resume_token\ttoken\navailable\t4096\n", stderr=b""
    )
    list_result = Mock(returncode=0, stdout=b"tank/debian@s1\t11\ntank/debian@s2\t12\n", stderr=b"")

    with patch("mirror.downstream.receive._run_zfs", side_effect=[exists_result, get_result, list_result]):
        state = query_zfs_state("tank/debian")

    assert state == {
        "status": "interrupted",
        "dataset_guid": "10",
        "available": 4096,
        "resume_token": "token",
        "snapshots": [{"name": "s1", "guid": "11"}, {"name": "s2", "guid": "12"}],
    }


def test_query_zfs_state_uses_parent_capacity_for_new_dataset() -> None:
    """A missing receive target reports its nearest existing parent's capacity."""
    missing = Mock(returncode=1, stdout=b"", stderr=b"cannot open: dataset does not exist\n")
    parent = Mock(returncode=0, stdout=b"8192\n", stderr=b"")

    with patch("mirror.downstream.receive._run_zfs", side_effect=[missing, parent]):
        state = query_zfs_state("tank/incoming/debian")

    assert state == {"status": "not_initialized", "available": 8192}


def test_receive_zfs_verifies_target_guid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A successful process is rejected if the resulting snapshot differs."""
    config = write_configs(
        tmp_path,
        {
            "method": "zfs", "dataset": "tank/debian",
            "publication_root": str(tmp_path / "published"),
            "staging_root": str(tmp_path / "staging"),
        },
    )
    monkeypatch.setattr("mirror.downstream.receive.receive_zfs", lambda dataset, stream: {"status": "received"})
    monkeypatch.setattr(
        "mirror.downstream.receive.query_zfs_state",
        Mock(side_effect=[{"status": "not_initialized"}, {"status": "ready", "snapshots": [{"name": "s2", "guid": "wrong"}]}]),
    )

    with pytest.raises(ReceiveError, match="GUID"):
        handle_request(
            "origin",
            config,
            {"op": "zfs_receive", "package": "debian", "method": "zfs", "transfer_id": "t1", "target_guid": "12"},
            io.BytesIO(b"stream"),
        )


def test_receive_zfs_rejects_enabled_local_writer(tmp_path: Path) -> None:
    """A local sync writer cannot share a receiver-owned dataset."""
    config = write_configs(
        tmp_path,
        {
            "method": "zfs", "dataset": "tank/debian",
            "publication_root": str(tmp_path / "published"),
            "staging_root": str(tmp_path / "staging"),
        },
    )
    main = json.loads(config.read_text())
    main["packages"] = {"debian": {"disabled": False}}
    config.write_text(json.dumps(main))

    with pytest.raises(ReceiveError, match="absent or disabled"):
        handle_request("origin", config, {"op": "zfs_state", "package": "debian", "method": "zfs"}, io.BytesIO())


def test_receive_writes_machine_readable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forced-command failures are JSON and do not emit tracebacks."""
    output = io.StringIO()
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)

    result = receive("origin", "/etc/mirror/config.json", stdin=io.BytesIO(), stdout=output)

    assert result == 1
    assert json.loads(output.getvalue()) == {"ok": False, "error": "SSH_ORIGINAL_COMMAND is required"}


def test_receive_cli_exits_with_protocol_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI forwards the restricted receiver status code."""
    monkeypatch.setattr("mirror.downstream.receive.receive", lambda upstream, config: 7)

    result = CliRunner().invoke(main, ["receive", "origin", "--config", "/tmp/config.json"])

    assert result.exit_code == 7


def test_published_replica_requires_disabled_local_package(tmp_path: Path) -> None:
    """Only a configured receiver-only package may be relayed downstream."""
    config = write_configs(
        tmp_path,
        {
            "method": "zfs", "dataset": "tank/debian",
            "publication_root": str(tmp_path / "published"),
            "staging_root": str(tmp_path / "staging"),
        },
    )
    config.write_text(
        json.dumps({
            "settings": {"statfile": str(tmp_path / "stat.json")},
            "packages": {"debian": {"disabled": True}},
        })
    )
    state = {
        "packages": {
            "debian": {
                "upstream_id": "origin", "dataset": "tank/debian", "published_guid": "12",
                "published_generation_root": str(tmp_path / "published" / "generations" / "12" / "root"),
            }
        }
    }
    (tmp_path / "downstream-receives.json").write_text(json.dumps(state))
    (tmp_path / "published" / "generations" / "12" / "root").mkdir(parents=True)

    assert published_replica(config, "debian") == (
        "tank/debian", "12", tmp_path / "published" / "generations" / "12" / "root",
    )
    main = json.loads(config.read_text())
    main["packages"]["debian"]["disabled"] = False
    config.write_text(json.dumps(main))
    assert published_replica(config, "debian") is None


def test_refuse_changed_base_before_receiving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = write_configs(tmp_path, {
        "method": "zfs", "dataset": "tank/debian",
        "publication_root": str(tmp_path / "pub"), "staging_root": str(tmp_path / "stage"),
    })
    state = {"status": "ready", "snapshots": [{"name": "s3", "guid": "103"}]}
    monkeypatch.setattr("mirror.downstream.receive.query_zfs_state", lambda dataset: state)
    receive_stream = Mock()
    monkeypatch.setattr("mirror.downstream.receive.receive_zfs", receive_stream)
    request = {"op": "zfs_receive", "package": "debian", "method": "zfs",
               "transfer_id": "job", "target_guid": "104", "base_guid": "102"}
    with pytest.raises(ReceiveError, match="base GUID changed"):
        handle_request("origin", config, request, io.BytesIO())
    receive_stream.assert_not_called()


def test_sender_receiver_wire_compatibility() -> None:
    from mirror.downstream.routes import Route

    route = Route("peer", "mirror", "/key", 22, "mirrorpy", "zfs")
    for base in (None, "16"):
        command = route.command("debian", "zfs_receive", transfer_id="t1", target_guid="23", base_guid=base, method=route.method)
        assert decode_request(command[-1]) == {
            "package": "debian", "method": "zfs", "transfer_id": "t1", "target_guid": "23",
            "base_guid": base, "op": "zfs_receive",
        }


@pytest.mark.parametrize("dataset", ["-tank/incoming", "tank", "tank/../archive"])
def test_reject_unsafe_dataset(tmp_path: Path, dataset: str) -> None:
    config = write_configs(tmp_path, {
        "method": "zfs", "dataset": dataset,
        "staging_root": str(tmp_path / "stage"), "publication_root": str(tmp_path / "views"),
    })
    with pytest.raises(ReceiveError, match="invalid dataset"):
        load_upstream_package(config, "origin", "debian")
