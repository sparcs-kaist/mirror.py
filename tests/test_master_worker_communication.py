import os
import threading
from unittest.mock import patch

import pytest

from mirror.socket.worker import WorkerClient, WorkerServer


@pytest.fixture
def connected_worker(tmp_path):
    socket_path = tmp_path / "worker.sock"
    server = WorkerServer(socket_path)
    server.set_version("1.0.0-test")
    server.start()
    try:
        client = WorkerClient(socket_path)
        client.set_version("1.0.0-test")
        with client:
            yield server, client
    finally:
        server.stop()


def test_command_reaches_worker(connected_worker):
    _, client = connected_worker
    command = ["rsync", "-av", "/src", "/dst"]
    with patch("mirror.worker.process.create") as create:
        create.return_value.pid = 1234
        response = client.execute_command(
            job_id="test-debian", commandline=command, env={"DEBUG": "1"},
            uid=os.getuid(), gid=os.getgid(), nice=10,
        )
        assert response["job_id"] == "test-debian"
        assert response["status"] == "started"
        assert response["job_pid"] == 1234
        create.assert_called_once_with(
            job_id="test-debian", commandline=command, env={"DEBUG": "1"},
            uid=os.getuid(), gid=os.getgid(), nice=10, log_path=None, log_helper_command=None,
        )


def test_completion_reaches_master_over_socket(connected_worker):
    server, client = connected_worker
    delivered = threading.Event()
    with patch("mirror.sync.on_sync_done", side_effect=lambda *args: delivered.set()) as done:
        assert client.ping() == {"message": "pong"}
        server.send_finished_notification("test-debian", False, 7)
        assert delivered.wait(2)
        done.assert_called_once_with("test-debian", False, 7)


def test_supervisor_reconnects_after_worker_restart(tmp_path):
    """The WorkerClientSupervisor must reconnect after the worker server restarts."""
    import time

    from mirror.socket.worker import WorkerClientSupervisor, WorkerServer

    sock = tmp_path / "supervisor.sock"

    server1 = WorkerServer(sock)
    server1.start()

    supervisor = WorkerClientSupervisor(socket_path=sock)
    supervisor.set_version("test")
    supervisor.start()

    try:
        # Wait for initial connect (poll up to 5s).
        for _ in range(50):
            if supervisor.is_connected:
                break
            time.sleep(0.1)
        assert supervisor.is_connected, "initial connect did not succeed"

        # Stop the server and ensure the supervisor flips disconnected.
        server1.stop()
        for _ in range(50):
            if not supervisor.is_connected:
                break
            time.sleep(0.1)
        assert not supervisor.is_connected, "supervisor did not detect disconnect"

        # Restart server; supervisor should reconnect within ~5s.
        # IMPORTANT: it backs off up to 30s, so for the test we wait long enough
        # for at least one retry. Initial backoff is 1s, so ~5s is plenty
        # if we restart immediately after first failure.
        server2 = WorkerServer(sock)
        server2.start()
        try:
            for _ in range(60):
                if supervisor.is_connected:
                    break
                time.sleep(0.5)
            assert supervisor.is_connected, "supervisor did not reconnect"
        finally:
            server2.stop()
    finally:
        supervisor.stop()


def test_supervisor_fires_reconnect_event_only_after_initial(tmp_path):
    """MASTER.WORKER_RECONNECTED must fire on reconnect, not on initial connect."""
    import time

    import mirror.event as event_mod
    from mirror.socket.worker import WorkerClientSupervisor, WorkerServer

    sock = tmp_path / "reconnect_event.sock"

    seen = []

    def _listener(*args, **kwargs):
        seen.append(("MASTER.WORKER_RECONNECTED", args, kwargs))

    event_mod.on("MASTER.WORKER_RECONNECTED", _listener)
    try:
        server1 = WorkerServer(sock)
        server1.start()

        supervisor = WorkerClientSupervisor(socket_path=sock)
        supervisor.set_version("test")
        supervisor.start()

        try:
            for _ in range(50):
                if supervisor.is_connected:
                    break
                time.sleep(0.1)
            assert supervisor.is_connected
            time.sleep(0.5)
            assert seen == [], "event fired on initial connect"

            server1.stop()
            for _ in range(50):
                if not supervisor.is_connected:
                    break
                time.sleep(0.1)

            server2 = WorkerServer(sock)
            server2.start()
            try:
                for _ in range(60):
                    if supervisor.is_connected:
                        break
                    time.sleep(0.5)
                assert supervisor.is_connected
                # give event listener a moment
                time.sleep(0.5)
                assert len(seen) >= 1, "expected reconnect event"
            finally:
                server2.stop()
        finally:
            supervisor.stop()
    finally:
        event_mod.off("MASTER.WORKER_RECONNECTED", _listener)


def test_supervisor_stops_cleanly(tmp_path):
    """supervisor.stop() must terminate the thread within the join timeout."""
    import time

    from mirror.socket.worker import WorkerClientSupervisor

    # Point at a non-existent socket so it loops in backoff.
    supervisor = WorkerClientSupervisor(socket_path=tmp_path / "nope.sock")
    supervisor.start()
    time.sleep(0.5)
    supervisor.stop(join_timeout=10.0)
    assert supervisor._thread is not None
    assert not supervisor._thread.is_alive()
