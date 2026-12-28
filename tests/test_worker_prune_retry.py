"""prune_finished retries notification and force-prunes after budget."""

import socket
import threading
from unittest.mock import patch

import mirror.socket.worker
from mirror.worker import process


def test_prune_force_prunes_after_attempt_budget(
    finished_job_factory,
    patch_worker_notification,
):
    job = finished_job_factory("pr_test")
    job._notify_attempts = 0

    raised_count = {"n": 0}

    def _raising(*args, **kwargs):
        raised_count["n"] += 1
        raise ConnectionError("no client")

    try:
        with patch_worker_notification(_raising):
            for attempt in range(1, process.NOTIFY_ATTEMPT_BUDGET):
                process.prune_finished()
                assert process.get("pr_test") is not None, (
                    f"job was pruned early after attempt {attempt}"
                )
            # This call pushes attempts to NOTIFY_ATTEMPT_BUDGET -> force-prune
            process.prune_finished()
            assert process.get("pr_test") is None

        assert raised_count["n"] >= process.NOTIFY_ATTEMPT_BUDGET
    finally:
        with process._jobs_lock:
            process._jobs.pop("pr_test", None)


def test_prune_succeeds_when_notification_works(
    finished_job_factory,
    patch_worker_notification,
):
    sent = []

    def _ok(job_id, success, returncode):
        sent.append((job_id, success, returncode))

    finished_job_factory("pr_ok")

    try:
        with patch_worker_notification(_ok):
            process.prune_finished()
        assert ("pr_ok", True, 0) in sent
        assert process.get("pr_ok") is None
    finally:
        with process._jobs_lock:
            process._jobs.pop("pr_ok", None)


def test_prune_requeues_when_all_connected_clients_disconnect(tmp_path, finished_job_factory):
    """A failed broadcast must leave a finished job available for retry."""
    server = mirror.socket.worker.WorkerServer(tmp_path / "worker.sock")
    server_side, client_side = socket.socketpair()
    server._connection_slots.acquire()
    with server._connections_lock:
        server._connections.append(server_side)
        server._connection_send_locks[server_side] = threading.Lock()
    client_side.close()
    job = finished_job_factory("pr_disconnected")
    retry_server_side = None
    retry_client_side = None

    try:
        with patch.object(mirror.socket.worker, "_instance", server):
            process.prune_finished()

            assert process.get("pr_disconnected") is job
            assert job._notify_attempts == 1
            assert server.client_count == 0

            retry_server_side, retry_client_side = socket.socketpair()
            server._connection_slots.acquire()
            with server._connections_lock:
                server._connections.append(retry_server_side)
                server._connection_send_locks[retry_server_side] = threading.Lock()

            process.prune_finished()

        assert process.get("pr_disconnected") is None
    finally:
        server._close_connection(server_side)
        if retry_server_side is not None:
            server._close_connection(retry_server_side)
        if retry_client_side is not None:
            retry_client_side.close()
        with process._jobs_lock:
            process._jobs.pop("pr_disconnected", None)
