"""Private checkpoint channel between a worker job and its child process."""

import json
import os
import socket
from types import TracebackType
from typing import Any

from mirror.socket.protocol import ProtocolError, recv_message, send_message


CHECKPOINT_FD_ENV = "MIRROR_NPM_CHECKPOINT_FD"
MAX_CHECKPOINT_SIZE = 2 * 1024 * 1024


def normalize_checkpoint_state(state: object) -> dict[str, Any]:
    """Return a detached, bounded JSON checkpoint object.

    Args:
        state: Candidate checkpoint mapping.

    Returns:
        A JSON-safe detached checkpoint mapping.
    """
    if not isinstance(state, dict):
        raise ValueError("npm checkpoint state must be an object")
    try:
        encoded = json.dumps(state, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("npm checkpoint state must be JSON serializable") from exc
    if len(encoded) > MAX_CHECKPOINT_SIZE:
        raise ValueError(
            f"npm checkpoint state exceeds {MAX_CHECKPOINT_SIZE} bytes"
        )
    decoded = json.loads(encoded.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("npm checkpoint state must be an object")
    return decoded


def normalize_run_id(run_id: object) -> str:
    """Validate and return a checkpoint run identifier.

    Args:
        run_id: Candidate run identifier.

    Returns:
        Validated run identifier.
    """
    if not isinstance(run_id, str) or not run_id or len(run_id) > 128:
        raise ValueError("npm checkpoint run_id must be a non-empty string up to 128 characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in run_id):
        raise ValueError("npm checkpoint run_id must not contain control characters")
    return run_id


class CheckpointClient:
    """Read and persist npm checkpoints through a worker-owned private socket.

    Args:
        fd: Inherited socket descriptor. When omitted, read it from the worker
            environment.

    Attributes:
        state: Last checkpoint acknowledged by the master.
    """

    def __init__(self, fd: int | None = None) -> None:
        if fd is None:
            raw_fd = os.environ.get(CHECKPOINT_FD_ENV)
            if raw_fd is None:
                raise OSError("npm checkpoint channel is unavailable")
            try:
                fd = int(raw_fd)
            except ValueError as exc:
                raise OSError("npm checkpoint descriptor is invalid") from exc
        if isinstance(fd, bool) or not isinstance(fd, int) or fd < 0:
            raise OSError("npm checkpoint descriptor is invalid")
        self._fd = fd
        self._socket: socket.socket | None = None
        self._run_id: str | None = None
        self.state: dict[str, Any] = {}

    def __enter__(self) -> "CheckpointClient":
        if self._socket is not None:
            raise RuntimeError("npm checkpoint client is already open")
        try:
            self._socket = socket.socket(fileno=self._fd)
            message = recv_message(self._socket)
            if message.get("type") != "init":
                raise ProtocolError("Expected npm checkpoint init message")
            self._run_id = normalize_run_id(message.get("run_id"))
            self.state = normalize_checkpoint_state(message.get("state"))
            return self
        except Exception:
            self.close()
            raise

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        """Close the inherited checkpoint socket.

        Returns:
            None.
        """
        sock = self._socket
        self._socket = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def save(self, state: dict[str, Any]) -> None:
        """Block until the master durably accepts a new checkpoint.

        Args:
            state: Complete checkpoint state to persist.

        Returns:
            None.

        Raises:
            OSError: The worker connection closes or persistence is rejected.
        """
        if self._socket is None or self._run_id is None:
            raise OSError("npm checkpoint client is not open")
        normalized = normalize_checkpoint_state(state)
        try:
            send_message(
                self._socket,
                {"type": "checkpoint", "run_id": self._run_id, "state": normalized},
            )
            response = recv_message(self._socket)
        except (ConnectionError, OSError, ProtocolError, TimeoutError) as exc:
            raise OSError("npm checkpoint worker connection was lost") from exc
        if response.get("type") != "ack" or response.get("run_id") != self._run_id:
            raise OSError("npm checkpoint worker returned an invalid acknowledgement")
        batch = response.get("batch")
        if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1:
            raise OSError("npm checkpoint worker returned an invalid batch")
        if response.get("success") is not True:
            raise OSError("npm checkpoint persistence was rejected")
        self.state = normalized


__all__ = [
    "CHECKPOINT_FD_ENV",
    "MAX_CHECKPOINT_SIZE",
    "CheckpointClient",
    "normalize_checkpoint_state",
    "normalize_run_id",
]
