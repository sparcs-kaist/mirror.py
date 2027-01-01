"""Tests for durable checkpoints retained by the worker."""

import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

import mirror.plugin
import mirror.sync
from mirror.socket import worker as worker_module
from mirror.socket.base import RPCError
from mirror.socket.protocol import recv_message, send_message
from mirror.socket.worker import WorkerClient, WorkerServer
from mirror.structure import Package
from mirror.worker import process
from mirror.worker.checkpoint import CheckpointClient, MAX_CHECKPOINT_SIZE


@pytest.fixture(autouse=True)
def isolated_checkpoint_jobs(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Stop and remove jobs created by checkpoint tests."""
    monkeypatch.setitem(
        mirror.sync._builtin_hooks,
        "sample",
        mirror.sync.BuiltinHooks(checkpoint=lambda package, pending: True),
    )
    monkeypatch.setitem(
        mirror.plugin._registry,
        "sample",
        mirror.plugin.sync_plugin(name="sample", execute=lambda package, logger: None),
    )
    yield
    with process._jobs_lock:
        jobs = list(process._jobs.values())
        process._jobs.clear()
    for job in jobs:
        job.stop(timeout=0.2)


def test_private_state_follows_running_method_only(reload_package_factory: Callable) -> None:
    cfg = reload_package_factory("job")
    state = {"cursor": "private"}
    info = {"sample": state, "unknown": state, "running_synctype": "sample"}
    cfg["status"] = {"status": "SYNC", "statusinfo": info}
    job = Package.from_dict(cfg)
    assert job.statusinfo.sync_state == {"sample": state}
    assert "private" not in str(job.to_status_dict())
    cfg["status"]["status"] = "ACTIVE"
    assert Package.from_dict(cfg).statusinfo.sync_state == {}
    assert Package.StatusInfo.from_dict({"sample": []}, "sample").sync_state == {}
    assert Package.StatusInfo.from_dict(info, "unknown").sync_state == {}


@pytest.mark.parametrize("method", ["plugins", "runninglog", "sync_state", "pending_removal"])
def test_checkpoint_cannot_claim_reserved_fields(method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(mirror.sync._builtin_hooks, method, mirror.sync.get_hooks("sample"))
    monkeypatch.setitem(mirror.plugin._registry, method, mirror.plugin.get_record("sample"))
    assert Package.StatusInfo.from_dict({method: {"cursor": "value"}}, method).sync_state == {}


def test_master_rejects_missing_or_failed_checkpoint_handler(reload_package_factory: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    job = Package.from_dict(reload_package_factory("job"))
    pending = {"run_id": "run", "batch": 1, "state": {}}
    with patch.object(worker_module, "ack_checkpoint") as ack:
        mirror.sync.acknowledge_checkpoint(job, pending)
        ack.assert_called_once_with("job", "run", 1, False)
        job.synctype = "sample"
        mirror.sync.acknowledge_checkpoint(job, pending)
        ack.assert_called_with("job", "run", 1, True)

        def fail(package: Package, message: dict) -> bool:
            raise OSError("disk full")

        monkeypatch.setitem(mirror.sync._builtin_hooks, "sample", mirror.sync.BuiltinHooks(checkpoint=fail))
        mirror.sync.acknowledge_checkpoint(job, pending)
        ack.assert_called_with("job", "run", 1, False)


def _wait_for_checkpoint(client: WorkerClient, job_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        progress = client.get_progress(job_id)
        checkpoint = progress.get("checkpoint")
        if checkpoint is not None:
            return checkpoint
        time.sleep(0.01)
    raise AssertionError("checkpoint did not reach the worker")


def _checkpoint_child(exit_on_rejection: bool = False) -> list[str]:
    body = (
        "from mirror.worker.checkpoint import CheckpointClient; "
        "client = CheckpointClient(); "
        "client.__enter__(); "
        "assert client.state == {'cursor': 'old'}; "
    )
    if exit_on_rejection:
        body += (
            "import sys; "
            "\ntry: client.save({'cursor': 'new'})\n"
            "except OSError: client.close(); sys.exit(7)\n"
            "else: client.close(); sys.exit(8)\n"
        )
    else:
        body += "client.save({'cursor': 'new'}); client.close()"
    return [sys.executable, "-c", body]


def test_checkpoint_survives_master_disconnect_until_ack(tmp_path: Path) -> None:
    socket_path = tmp_path / "worker.sock"
    server = WorkerServer(socket_path)
    server.start()
    try:
        first = WorkerClient(socket_path)
        first.connect()
        first.execute_command(
            job_id="sample",
            commandline=_checkpoint_child(),
            env={},
            sync_method="sample",
            uid=os.getuid(),
            gid=os.getgid(),
            checkpoint={"run_id": "run-1", "state": {"cursor": "old"}},
        )
        checkpoint = _wait_for_checkpoint(first, "sample")
        assert checkpoint == {
            "run_id": "run-1",
            "batch": 1,
            "state": {"cursor": "new"},
        }
        first.disconnect()

        with WorkerClient(socket_path) as second:
            assert second.get_progress("sample")["checkpoint"] == checkpoint
            assert second.ack_checkpoint("sample", "run-1", 1, True) == {
                "status": "acknowledged",
                "run_id": "run-1",
                "batch": 1,
            }
            assert second.ack_checkpoint("sample", "run-1", 1, True)["status"] == "already_acknowledged"
        job = process.get("sample")
        assert job is not None
        assert job.process.wait(timeout=5) == 0
    finally:
        server.stop()


def test_rejected_checkpoint_reaches_child() -> None:
    job = process.create(
        "sample-rejected",
        _checkpoint_child(exit_on_rejection=True),
        {},
        os.getuid(),
        os.getgid(),
        0,
        checkpoint={"run_id": "run-rejected", "state": {"cursor": "old"}},
    )
    deadline = time.monotonic() + 5
    while job.checkpoint_snapshot() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.checkpoint_snapshot()["batch"] == 1
    job.acknowledge_checkpoint("run-rejected", 1, False)
    assert job.process.wait(timeout=5) == 7


def test_checkpoint_client_reports_worker_disconnect() -> None:
    worker_socket, child_socket = socket.socketpair()

    def worker() -> None:
        send_message(
            worker_socket,
            {"type": "init", "run_id": "lost-worker", "state": {}},
        )
        assert recv_message(worker_socket)["type"] == "checkpoint"
        worker_socket.close()

    thread = threading.Thread(target=worker)
    thread.start()
    with CheckpointClient(child_socket.detach()) as client:
        with pytest.raises(OSError, match="connection was lost"):
            client.save({"cursor": "unpersisted"})
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_stale_checkpoint_ack_is_rejected(tmp_path: Path) -> None:
    socket_path = tmp_path / "worker.sock"
    server = WorkerServer(socket_path)
    server.start()
    try:
        with WorkerClient(socket_path) as client:
            client.execute_command(
                job_id="sample-stale",
                commandline=_checkpoint_child(),
                env={},
                sync_method="sample",
                uid=os.getuid(),
                gid=os.getgid(),
                checkpoint={"run_id": "current", "state": {"cursor": "old"}},
            )
            _wait_for_checkpoint(client, "sample-stale")
            with pytest.raises(RPCError, match="run_id does not match"):
                client.ack_checkpoint("sample-stale", "stale", 1, True)
            client.ack_checkpoint("sample-stale", "current", 1, True)
    finally:
        server.stop()


def test_checkpoint_payload_is_bounded_and_requires_support(tmp_path: Path) -> None:
    oversized = {"value": "x" * MAX_CHECKPOINT_SIZE}
    with pytest.raises(ValueError, match="exceeds"):
        process.Job("large", ["true"], {}, os.getuid(), os.getgid(), 0, checkpoint={"run_id": "r", "state": oversized})

    server = WorkerServer(tmp_path / "worker.sock")
    with pytest.raises(ValueError, match="unavailable for sync method 'rsync'"):
        server._handle_execute_command(
            job_id="unsupported",
            commandline=["true"],
            env={},
            sync_method="rsync",
            uid=os.getuid(),
            gid=os.getgid(),
            checkpoint={"run_id": "r", "state": {}},
        )


def test_checkpoint_is_unavailable_in_standalone_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mirror.sync, "_standalone_mode", True)
    with pytest.raises(ValueError, match="unavailable in standalone mode"):
        worker_module.execute_command(
            job_id="sample",
            commandline=["true"],
            env={},
            sync_method="sample",
            uid=os.getuid(),
            gid=os.getgid(),
            checkpoint={"run_id": "run", "state": {}},
        )


def test_checkpoint_descriptors_close_when_process_start_fails() -> None:
    job = process.Job(
        "failed-start",
        ["missing"],
        {},
        os.getuid(),
        os.getgid(),
        0,
        checkpoint={"run_id": "failed", "state": {}},
    )
    with patch("mirror.worker.process.subprocess.Popen", side_effect=OSError("spawn failed")):
        with pytest.raises(OSError, match="spawn failed"):
            job.start()
    assert job._checkpoint_socket is None
    assert job._checkpoint_child_socket is None
