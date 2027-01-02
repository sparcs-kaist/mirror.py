"""Generic worker pipeline and retained-result behavior."""

import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from mirror.socket.base import BaseClient, RPCError
from mirror.socket.worker import WorkerClient, WorkerServer
from mirror.worker import process


@pytest.fixture(autouse=True)
def isolate_worker_state():
    with process._jobs_lock:
        process._jobs.clear()
        process._results.clear()
    yield
    with process._jobs_lock:
        jobs = list(process._jobs.values())
    for job in jobs:
        if job.is_running:
            job.stop(timeout=0.2)
    with process._jobs_lock:
        process._jobs.clear()
        process._results.clear()


def wait_for_result(job_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        process.prune_finished()
        result = process.get_result(job_id)
        if result is not None:
            return result
        time.sleep(0.01)
    raise AssertionError(f"pipeline {job_id} did not finish")


def test_pipeline_connects_stages_and_retains_bounded_stdout() -> None:
    secret = "resume-token"
    source = [sys.executable, "-c", f"print({secret!r})"]
    upper = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.write(sys.stdin.read().upper())",
    ]

    job = process.create_pipeline(
        "pipeline-output",
        [source, upper],
        {},
        os.getuid(),
        os.getgid(),
        0,
        capture_output=True,
    )

    with patch("mirror.socket.worker.send_finished_notification") as notify:
        result = wait_for_result(job.id)
    assert result["success"] is True
    assert result["returncodes"] == [0, 0]
    assert result["stdout"] == "RESUME-TOKEN\n"
    notify.assert_not_called()
    assert process.get(job.id) is None
    assert process.acknowledge_result(job.id) is True
    assert process.get_result(job.id) is None


def test_pipeline_reports_each_stage_failure() -> None:
    job = process.create_pipeline(
        "pipeline-failure",
        [
            [sys.executable, "-c", "raise SystemExit(7)"],
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        ],
        {},
        os.getuid(),
        os.getgid(),
        0,
    )

    result = wait_for_result(job.id)
    assert result["success"] is False
    assert result["returncodes"] == [7, 0]
    assert result["returncode"] == 7


def test_pipeline_rejects_unbounded_control_output() -> None:
    job = process.create_pipeline(
        "pipeline-large-output",
        [[sys.executable, "-c", "print('x' * 65536)"]],
        {},
        os.getuid(),
        os.getgid(),
        0,
        capture_output=True,
    )

    result = wait_for_result(job.id)
    assert result["success"] is False
    assert result["output_error"] == "stdout_limit_exceeded"
    assert "stdout" not in result


def test_pipeline_info_redacts_commands_and_exposes_stages() -> None:
    token = "sensitive-resume-token"
    job = process.create_pipeline(
        "pipeline-redacted",
        [[sys.executable, "-c", "import time; time.sleep(1)", token]],
        {},
        os.getuid(),
        os.getgid(),
        0,
    )
    info = job.info()

    assert info["commandline"] == ["<redacted>"]
    assert token not in repr(info)
    assert len(info["stages"]) == 1


def test_worker_pipeline_result_survives_client_restart(tmp_path: Path) -> None:
    server = WorkerServer(tmp_path / "worker.sock")
    server.start()
    try:
        with WorkerClient(server.socket_path) as first:
            assert "execute_pipeline" in first.status()["capabilities"]
            assert first.get_result("missing") is None
            started = first.execute_pipeline(
                job_id="pipeline-rpc",
                commands=[[sys.executable, "-c", "print('ok')"]],
                env={},
                uid=os.getuid(),
                gid=os.getgid(),
                capture_output=True,
            )
            assert started["status"] == "started"

        deadline = time.monotonic() + 5
        result = None
        with WorkerClient(server.socket_path) as second:
            while time.monotonic() < deadline and result is None:
                result = second.get_result("pipeline-rpc")
                time.sleep(0.01)
            assert result is not None
            assert result["stdout"] == "ok\n"
            assert second.acknowledge_result("pipeline-rpc") == {
                "job_id": "pipeline-rpc",
                "acknowledged": True,
            }
            assert second.get_result("pipeline-rpc") is None
    finally:
        server.stop()


def test_pipeline_rpc_rejects_non_master_role(tmp_path: Path) -> None:
    server = WorkerServer(tmp_path / "worker.sock")
    server.start()
    try:
        with BaseClient(server.socket_path, role="cli") as client:
            with pytest.raises(RPCError, match="master role"):
                client.send_command("get_result", job_id="secret")
            with pytest.raises(RPCError, match="master role"):
                client.send_command(
                    "execute_pipeline",
                    job_id="forbidden",
                    commands=[["true"]],
                    env={},
                    uid=os.getuid(),
                    gid=os.getgid(),
                )
    finally:
        server.stop()
