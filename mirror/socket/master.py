"""
Master socket server and client for mirror.py

Provides MasterServer/MasterClient classes,
module-level instance management, and convenience functions.
"""

import mirror
import time

from pathlib import Path
from typing import Optional

from .protocol import expose
from .base import BaseServer, BaseClient

def _default_master_socket_path() -> Path:
    """Resolve the master socket path, preferring config.SOCKET_PATH when set."""
    try:
        import mirror.config
        configured = getattr(mirror.config, "SOCKET_PATH", None)
    except Exception:
        configured = None
    if configured:
        p = Path(str(configured))
        if p.suffix == ".sock":
            return p
        return p / "master.sock"
    return mirror.RUN_PATH / "master.sock"


def _resolve_master_socket_perms() -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Resolve master socket (uid, gid, mode) from the loaded config.

    Returns (None, None, None) when no socket settings are configured, which
    preserves the default behavior (mode 0o600, no chown).
    """
    conf = getattr(mirror, "conf", None)
    socket_settings = getattr(conf, "socket", None)
    if socket_settings is None:
        return (None, None, None)
    return (socket_settings.uid, socket_settings.gid, socket_settings.mode)


MASTER_SOCKET_PATH = mirror.RUN_PATH / "master.sock"  # legacy default constant

# Module-level instance (initialized via init_instance)
_instance: Optional["MasterServer | MasterClient"] = None


# --- Classes ---


class MasterServer(BaseServer):
    """Master daemon server with built-in command handlers

    Args:
        socket_path(Path | str, optional): Socket file path
    """

    def __init__(self, socket_path: Optional[Path | str] = None):
        if socket_path is None:
            socket_path = _default_master_socket_path()
        uid, gid, mode = _resolve_master_socket_perms()
        super().__init__(
            socket_path,
            role="master",
            socket_uid=uid,
            socket_gid=gid,
            socket_mode=mode,
        )
        self.started_at = time.time()

    @expose("ping")
    def _handle_ping(self) -> dict:
        """Health check"""
        return {"message": "pong"}

    @expose("status")
    def _handle_status(self) -> dict:
        """Get master daemon status"""
        return {
            "running": self.running,
            "role": self.role,
            "version": self._version,
            "socket": str(self.socket_path),
        }

    @expose("list_packages")
    def _handle_list_packages(self) -> dict:
        """List all packages"""
        return {"packages": [pkg.to_status_dict() for pkg in mirror.packages.values()]}

    @expose("start_sync")
    def _handle_start_sync(self, package_id: str) -> dict:
        """Start sync for a package"""
        import mirror.config
        import mirror.sync

        with mirror.config._sync_request_lock, mirror.config._reload_state_lock:
            package = mirror.packages.get(package_id)
            if package is None:
                raise ValueError(f"Package not found: {package_id}")
            if package.is_disabled():
                raise RuntimeError(f"Package {package_id} is disabled")
            if package.is_syncing():
                raise RuntimeError(f"Package {package_id} is already syncing")

            mirror.sync.start(package, trigger="manual")
        return {"package_id": package_id, "status": "started"}

    @expose("push_sync")
    def _handle_push_sync(self, package_id: str, extra_args: Optional[dict] = None) -> dict:
        """Trigger a one-shot push sync of a package.

        Args:
            package_id(str): Package identifier.
            extra_args(dict[str, str], optional): SSH_ORIGINAL_COMMAND and
                SSH_CONNECTION metadata to forward to the sync layer.
                Invalid or disallowed entries raise ValueError.

        Returns:
            result(dict): {"package_id", "status"} where status is "started" on
                success, or "already_running" if a sync was in flight.
        """
        import mirror.config
        import mirror.sync

        # Validate untrusted metadata before any early return or sync launch.
        if extra_args is not None:
            if not isinstance(extra_args, dict):
                raise ValueError("extra_args must be a dict[str, str] or null")
            extra_args = mirror.sync._validate_extra_args(extra_args)

        with mirror.config._sync_request_lock, mirror.config._reload_state_lock:
            package = mirror.packages.get(package_id)
            if package is None:
                raise ValueError(f"Package not found: {package_id}")
            if package.is_disabled():
                raise RuntimeError(f"Package {package_id} is disabled")
            if package.is_syncing():
                return {"package_id": package_id, "status": "already_running"}

            try:
                mirror.sync.start(package, trigger="push", extra_args=extra_args)
            except RuntimeError as exc:
                # Only the in_progress-race RuntimeError is idempotent. Any other
                # RuntimeError (e.g. missing execute callable, plugin failure) is a
                # real configuration problem that must surface to the caller.
                if "already in progress" in str(exc):
                    return {"package_id": package_id, "status": "already_running"}
                raise

        return {"package_id": package_id, "status": "started"}

    @expose("stop_sync")
    def _handle_stop_sync(self, package_id: str) -> dict:
        """Stop sync for a package"""
        import mirror.socket.worker

        package = mirror.packages.get(package_id)
        if package is None:
            raise ValueError(f"Package not found: {package_id}")
        if not package.is_syncing():
            raise RuntimeError(f"Package {package_id} is not syncing")

        result = mirror.socket.worker.stop_command(job_id=package_id)
        status = result.get("status") if isinstance(result, dict) else None
        if status != "stopped":
            raise RuntimeError(
                f"Failed to stop package {package_id}: "
                f"worker returned status {status!r}"
            )
        return {"package_id": package_id, "status": "stopped"}

    @expose("get_package")
    def _handle_get_package(self, package_id: str) -> dict:
        """Get package details"""
        package = mirror.packages.get(package_id)
        if package is None:
            raise ValueError(f"Package not found: {package_id}")
        return package.to_status_dict()

    @expose("reload")
    def _handle_reload(self, timeout: float = 30.0) -> dict:
        """Request a config reload; blocks the socket thread until the main loop processes it.

        Args:
            timeout(float): Server-side wait budget (seconds). Returns an error
                dict if the main loop does not signal completion in time.

        Returns:
            result(dict): The reload result from ``_perform_reload`` (or a timeout error).
        """
        from mirror.config.reload_controller import reload_controller
        return reload_controller.request_sync(timeout=float(timeout))

    @expose("get_runtime_info")
    def _handle_get_runtime_info(self) -> dict:
        """Return curated runtime info for read-only clients (e.g. the TUI).

        Only fields useful to external clients are exposed; uid/gid,
        maintainer, and plugin internals are intentionally omitted.
        """
        conf = mirror.conf
        pff = (conf.logger or {}).get("packagefileformat") or {}
        return {
            "mirrorname": conf.name,
            "hostname": conf.hostname,
            "localtimezone": conf.localtimezone,
            "logfolder": str(conf.logfolder),
            "webroot": str(conf.webroot),
            "log_base": pff.get("base"),
            "max_runtime_seconds": conf.max_runtime_seconds,
            "errorcontinuetime": conf.errorcontinuetime,
            "sync_methods": list(mirror.sync.methods),
            "daemon_started_at": self.started_at,
        }


class MasterClient(BaseClient):
    """Client for connecting to Master daemon

    Args:
        socket_path(Path | str, optional): Socket file path
    """

    def __init__(self, socket_path: Optional[Path | str] = None):
        if socket_path is None:
            socket_path = _default_master_socket_path()
        super().__init__(socket_path, role="cli")

    def ping(self) -> dict:
        """Health check"""
        return self.send_command("ping")

    def status(self) -> dict:
        """Get master daemon status"""
        return self.send_command("status")

    def list_packages(self) -> dict:
        """List all packages"""
        return self.send_command("list_packages")

    def start_sync(self, package_id: str) -> dict:
        """Start sync for a package"""
        return self.send_command("start_sync", package_id=package_id)

    def push_sync(self, package_id: str, extra_args: Optional[dict[str, str]] = None) -> dict:
        """Trigger a one-shot push sync"""
        return self.send_command("push_sync", package_id=package_id, extra_args=extra_args)

    def stop_sync(self, package_id: str) -> dict:
        """Stop sync for a package"""
        return self.send_command("stop_sync", package_id=package_id)

    def get_package(self, package_id: str) -> dict:
        """Get package details"""
        return self.send_command("get_package", package_id=package_id)

    def reload(self, timeout: float = 30.0) -> dict:
        """Send a reload RPC and return the result.

        ``timeout`` is sent as an RPC kwarg consumed server-side by
        ``ReloadController.request_sync``. ``recv_timeout`` is consumed locally
        by ``send_command`` (client-side socket recv); +5s slack so the client
        does not give up before the server can respond.
        """
        return self.send_command("reload", recv_timeout=timeout + 5.0, timeout=timeout)

    def get_runtime_info(self) -> dict:
        """Fetch daemon runtime info"""
        return self.send_command("get_runtime_info")


# --- Instance management ---


def init_instance(role: str, **kwargs) -> MasterServer | MasterClient:
    """Initialize and store the module-level master instance

    Args:
        role(str): "server" for MasterServer, "client" for MasterClient
        **kwargs: Arguments passed to the constructor

    Returns:
        instance(MasterServer | MasterClient): Initialized instance
    """
    global _instance

    if role == "server":
        _instance = MasterServer(**kwargs)
        if hasattr(mirror, "__version__"):
            _instance.set_version(mirror.__version__)
        _instance.start()
    elif role == "client":
        _instance = MasterClient(**kwargs)
        if hasattr(mirror, "__version__"):
            _instance.set_version(mirror.__version__)
        _instance.connect()
    else:
        raise ValueError(f"Invalid master role: {role}")

    return _instance


def stop_instance() -> None:
    """Stop the module-level master instance"""
    global _instance
    if _instance is None:
        return

    if isinstance(_instance, BaseServer):
        _instance.stop()
    elif isinstance(_instance, BaseClient):
        _instance.disconnect()

    _instance = None


# --- Convenience functions ---


def ping(socket_path: Optional[Path | str] = None) -> dict:
    """Health check via a temporary client"""
    with MasterClient(socket_path) as client:
        return client.ping()


def status(socket_path: Optional[Path | str] = None) -> dict:
    """Get master daemon status via a temporary client"""
    with MasterClient(socket_path) as client:
        return client.status()


def list_packages(socket_path: Optional[Path | str] = None) -> dict:
    """List all packages via a temporary client"""
    with MasterClient(socket_path) as client:
        return client.list_packages()


def start_sync(package_id: str, socket_path: Optional[Path | str] = None) -> dict:
    """Start sync for a package via a temporary client"""
    with MasterClient(socket_path) as client:
        return client.start_sync(package_id)


def push_sync(
    package_id: str,
    extra_args: Optional[dict[str, str]] = None,
    socket_path: Optional[Path | str] = None,
) -> dict:
    """Trigger a one-shot push sync via a temporary client"""
    with MasterClient(socket_path) as client:
        return client.push_sync(package_id, extra_args=extra_args)


def stop_sync(package_id: str, socket_path: Optional[Path | str] = None) -> dict:
    """Stop sync for a package via a temporary client"""
    with MasterClient(socket_path) as client:
        return client.stop_sync(package_id)


def get_package(package_id: str, socket_path: Optional[Path | str] = None) -> dict:
    """Get package details via a temporary client"""
    with MasterClient(socket_path) as client:
        return client.get_package(package_id)


def reload(socket_path: Optional[Path | str] = None, timeout: float = 30.0) -> dict:
    """Convenience wrapper for ``MasterClient.reload`` with auto-connect.

    Args:
        socket_path: Override for the master socket path. None falls back to default.
        timeout: Seconds to wait for the daemon to apply the reload.

    Returns:
        result(dict): Reload result from the master daemon.
    """
    with MasterClient(socket_path=socket_path) as client:
        return client.reload(timeout=timeout)


def get_runtime_info(socket_path: Optional[Path | str] = None) -> dict:
    """Fetch daemon runtime info via a temporary client

    Args:
        socket_path(Path | str, optional): Socket file path override.

    Returns:
        info(dict): Runtime info dict from the daemon.
    """
    with MasterClient(socket_path) as client:
        return client.get_runtime_info()


def get_master_client(socket_path: Optional[Path | str] = None) -> MasterClient:
    """Create and connect a MasterClient instance

    Args:
        socket_path(Path | str, optional): Socket file path

    Returns:
        client(MasterClient): Connected client instance
    """
    client = MasterClient(socket_path)
    client.connect()
    return client


def is_master_running(socket_path: Optional[Path | str] = None) -> bool:
    """Check if master daemon is running

    Args:
        socket_path(Path | str, optional): Socket file path

    Returns:
        alive(bool): True if master responds to ping
    """
    try:
        with MasterClient(socket_path) as client:
            client.ping()
            return True
    except Exception:
        return False


__all__ = [
    "MasterServer",
    "MasterClient",
    "MASTER_SOCKET_PATH",
    "_default_master_socket_path",
    "init_instance",
    "stop_instance",
    "get_master_client",
    "get_runtime_info",
    "is_master_running",
    "push_sync",
    "reload",
]
