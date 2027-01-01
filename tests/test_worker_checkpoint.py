"""Tests for durable npm checkpoints retained by the worker."""

import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from mirror.socket.base import RPCError
from mirror.socket.protocol import recv_message, send_message
from mirror.socket.worker import WorkerClient, WorkerServer
from mirror.worker import process
from mirror.worker.checkpoint import CheckpointClient, MAX_CHECKPOINT_SIZE


@pytest.fixture(autouse=True)
def isolated_checkpoint_jobs() -> Iterator[None]:
    """Stop and remove jobs created by checkpoint tests."""
    yield
    with process._jobs_lock:
        jobs = list(process._jobs.values())
        process._jobs.clear()
    for job in jobs:
        job.stop(timeout=0.2)


def _wait_for_checkpoint(client: WorkerClient, job_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        progress = client.get_progress(job_id)
        checkpoint = progress.get("npm_checkpoint")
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
            job_id="npm",
            commandline=_checkpoint_child(),
            env={},
            sync_method="npm",
            uid=os.getuid(),
            gid=os.getgid(),
            npm_checkpoint={"run_id": "run-1", "state": {"cursor": "old"}},
        )
        checkpoint = _wait_for_checkpoint(first, "npm")
        assert checkpoint == {
            "run_id": "run-1",
            "batch": 1,
            "state": {"cursor": "new"},
        }
        first.disconnect()

        with WorkerClient(socket_path) as second:
            assert second.get_progress("npm")["npm_checkpoint"] == checkpoint
            assert second.ack_npm_checkpoint("npm", "run-1", 1, True) == {
                "status": "acknowledged",
                "run_id": "run-1",
                "batch": 1,
            }
            assert second.ack_npm_checkpoint("npm", "run-1", 1, True)["status"] == "already_acknowledged"
        job = process.get("npm")
        assert job is not None
        assert job.process.wait(timeout=5) == 0
    finally:
        server.stop()


def test_rejected_checkpoint_reaches_child() -> None:
    job = process.create(
        "npm-rejected",
        _checkpoint_child(exit_on_rejection=True),
        {},
        os.getuid(),
        os.getgid(),
        0,
        npm_checkpoint={"run_id": "run-rejected", "state": {"cursor": "old"}},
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
                job_id="npm-stale",
                commandline=_checkpoint_child(),
                env={},
                sync_method="npm",
                uid=os.getuid(),
                gid=os.getgid(),
                npm_checkpoint={"run_id": "current", "state": {"cursor": "old"}},
            )
            _wait_for_checkpoint(client, "npm-stale")
            with pytest.raises(RPCError, match="run_id does not match"):
                client.ack_npm_checkpoint("npm-stale", "stale", 1, True)
            client.ack_npm_checkpoint("npm-stale", "current", 1, True)
    finally:
        server.stop()


def test_checkpoint_payload_is_bounded_and_npm_only(tmp_path: Path) -> None:
    oversized = {"value": "x" * MAX_CHECKPOINT_SIZE}
    with pytest.raises(ValueError, match="exceeds"):
        process.Job("large", ["true"], {}, os.getuid(), os.getgid(), 0, npm_checkpoint={"run_id": "r", "state": oversized})

    server = WorkerServer(tmp_path / "worker.sock")
    with pytest.raises(ValueError, match="only valid for the npm"):
        server._handle_execute_command(
            job_id="not-npm",
            commandline=["true"],
            env={},
            sync_method="rsync",
            uid=os.getuid(),
            gid=os.getgid(),
            npm_checkpoint={"run_id": "r", "state": {}},
        )


def test_checkpoint_descriptors_close_when_process_start_fails() -> None:
    job = process.Job(
        "failed-start",
        ["missing"],
        {},
        os.getuid(),
        os.getgid(),
        0,
        npm_checkpoint={"run_id": "failed", "state": {}},
    )
    with patch("mirror.worker.process.subprocess.Popen", side_effect=OSError("spawn failed")):
        with pytest.raises(OSError, match="spawn failed"):
            job.start()
    assert job._checkpoint_socket is None
    assert job._checkpoint_child_socket is None
