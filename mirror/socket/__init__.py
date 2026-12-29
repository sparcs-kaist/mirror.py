"""
Mirror.py Socket Communication Module

Provides Unix socket IPC between master daemon and worker processes
with automatic handshake protocol for version and role exchange.
"""

from typing import Any

from .base import BaseClient, BaseServer
from .protocol import (
    APP_NAME,
    HANDSHAKE_TIMEOUT,
    PROTOCOL_VERSION,
    HandshakeInfo,
    expose,
)


def init(role: str, **kwargs: Any) -> Any:
    """Initialize a socket server or client by role

    Args:
        role(str): "master" or "worker" for servers,
                   "client"/"master_client" for MasterClient,
                   "worker_client" for WorkerClient
        **kwargs: Arguments passed to the constructor

    Returns:
        instance(Any): Initialized server or connected client
    """
    from . import master, worker

    if role == "master":
        server = master.init_instance("server", **kwargs)
        worker.init_instance("client")  # spawns the reconnect supervisor
        return server

    elif role == "worker":
        return worker.init_instance("server", **kwargs)

    elif role in ("client", "master_client"):
        return master.init_instance("client", **kwargs)

    elif role == "worker_client":
        return worker.init_instance("client", **kwargs)

    else:
        raise ValueError(f"Invalid role: {role}")


def stop() -> None:
    """Stop all running servers and disconnect clients"""
    from . import master, worker

    master.stop_instance()
    worker.stop_instance()


__all__ = [
    "APP_NAME",
    "HANDSHAKE_TIMEOUT",
    "PROTOCOL_VERSION",
    "BaseClient",
    "BaseServer",
    "HandshakeInfo",
    "expose",
    "init",
    "stop",
]
