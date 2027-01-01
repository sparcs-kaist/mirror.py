import multiprocessing
import os
import signal
import time

import pytest

from mirror.command.worker import worker
from mirror.socket.worker import WorkerClient


@pytest.fixture
def worker_process(tmp_path):
    socket_path = tmp_path / "worker.sock"
    config_path = tmp_path / "config.json"
    config_path.write_text("{}")
    process = multiprocessing.get_context("spawn").Process(
        target=worker, args=(str(config_path),), kwargs={"socket_path": str(socket_path)}
    )
    process.start()
    try:
        deadline = time.monotonic() + 5
        while not socket_path.exists():
            assert process.is_alive(), process.exitcode
            assert time.monotonic() < deadline, "Worker socket did not appear"
            time.sleep(0.01)
        yield process, socket_path
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        if process.is_alive():
            process.kill()
            process.join(timeout=5)


def test_worker_execution_and_tasks(worker_process):
    process, socket_path = worker_process
    with WorkerClient(socket_path) as client:
        status = client.status()
        assert status["running"] is True
        assert status["role"] == "worker"

        for job_id in ("single", "all"):
            response = client.execute_command(
                job_id=job_id, sync_method="rsync", commandline=["sleep", "30"],
                env={}, uid=os.getuid(), gid=os.getgid(),
            )
            assert response["job_id"] == job_id
            assert response["status"] == "started"
            pid = response["job_pid"]
            assert pid > 0
            os.kill(pid, 0)
            assert client.get_progress(job_id)["syncing"] is True
            if job_id == "single":
                assert client.stop_command(job_id) == {"status": "stopped", "job_id": job_id}
            else:
                assert client.stop_command() == {"status": "all_stopped", "stopped_jobs": [job_id]}
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert client.get_progress(job_id)["syncing"] is False

    os.kill(process.pid, signal.SIGINT)
    process.join(timeout=5)
    assert process.exitcode == 0
