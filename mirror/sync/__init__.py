import mirror
import mirror.logger
import mirror.structure

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Thread

import click

# Hard-coded built-in entry-point references (module_path:attr)
_BUILTIN_ENTRY_POINTS: list[tuple[str, str]] = [
    ("mirror.sync.rsync", "plugin"),
    ("mirror.sync.ftpsync", "plugin"),
    ("mirror.sync.lftp", "plugin"),
    ("mirror.sync.bandersnatch", "plugin"),
    ("mirror.sync.npm", "plugin"),
    ("mirror.sync.local", "plugin"),
    ("mirror.sync.ubuntu", "plugin"),
    ("mirror.sync.jigdo", "plugin"),
    ("mirror.sync.debmirror", "plugin"),
    ("mirror.sync.apt_mirror2", "plugin"),
]


@dataclass(frozen=True)
class BuiltinHooks:
    """Optional operations provided by trusted built-in sync modules."""

    validate_settings: Callable[[mirror.structure.Package, mirror.structure.Packages, str], None] | None = None
    standalone: Callable[[str | None, str | None, dict], mirror.structure.Config] | None = None
    worker_command: click.Command | None = None
    checkpoint: Callable[[mirror.structure.Package, dict], bool] | None = None


_builtin_hooks: dict[str, BuiltinHooks] = {}
_no_hooks = BuiltinHooks()


def get_hooks(method: str) -> BuiltinHooks:
    """Resolve built-in operations without importing a user-supplied method name."""
    record = mirror.plugin.get_record(method)
    if record is None or record.type != "sync":
        return _no_hooks
    return _builtin_hooks.get(method, _no_hooks)


def acknowledge_checkpoint(package: mirror.structure.Package, checkpoint: dict) -> None:
    """Acknowledge a batch only after the owning sync method confirms persistence."""
    import mirror.socket.worker

    accepted = False
    try:
        handler = get_hooks(package.synctype).checkpoint
        if handler is None:
            raise ValueError(f"{package.synctype} does not support checkpoints")
        accepted = handler(package, checkpoint) is True
    except Exception as exc:
        mirror.log.error(f"Rejected checkpoint for {package.pkgid}: {exc}", exc_info=mirror.debug)
    mirror.socket.worker.ack_checkpoint(package.pkgid, checkpoint["run_id"], checkpoint["batch"], accepted)


methods = []
_ALLOWED_EXTRA_ENV_KEYS = frozenset({"SSH_ORIGINAL_COMMAND", "SSH_CONNECTION"})

# PRE/POST listeners for MASTER.PACKAGE_STATUS_UPDATE MUST NOT acquire
# _start_lock. set_status() fires PRE synchronously (wait=True) while holding
# _start_lock; a listener that re-enters _start_lock from the same or another
# thread would deadlock. In-tree audit: no such listener exists; only the POST
# web-status persistence listener _on_package_status_update in
# mirror/config/__init__.py, which does not touch _start_lock. PRE listeners
# now observe package.statusinfo.runninglog already set, because runninglog is
# assigned before set_status("SYNC") is called.
_start_lock = threading.Lock()
_extra_args: dict[str, dict[str, str]] = {}
_watchdog_fired: set[str] = set()
_preparing: dict[str, object] = {}


def is_preparing(pkgid: str) -> bool:
    """Return whether a launch can still submit a job to the worker."""
    with _start_lock:
        return pkgid in _preparing


# Standalone mode: when True, on_sync_done short-circuits to avoid any
# stat/web/status persistence, and execute_command runs in-process instead
# of delegating to the worker socket.
_standalone_mode: bool = False
_standalone_result: dict[str, tuple[bool, int | None]] = {}


def validate_sync_paths(method: str, src: str, dst: str | Path) -> tuple[str, Path]:
    """Validate required source and destination paths for a sync command.

    Args:
        method(str): Sync method name used in validation errors.
        src(str): Source URL or filesystem path.
        dst(str | Path): Destination filesystem path.

    Returns:
        paths(tuple[str, Path]): Validated source and destination.

    Raises:
        ValueError: If either path is empty or whitespace-only.
    """
    if not isinstance(src, str) or not src.strip():
        raise ValueError(f"{method} src is required")
    if isinstance(dst, str) and not dst.strip():
        raise ValueError(f"{method} dst is required")
    return src, Path(dst)


def set_standalone_mode(enabled: bool) -> None:
    """Enable or disable standalone execution mode.

    In standalone mode, on_sync_done records the result but does NOT write
    stat.json, status.json, or mutate package status. execute_command runs
    the subprocess in the foreground without a worker socket.

    Enabling standalone mode clears any previously recorded results so a reused
    pkgid cannot read a stale result from an earlier in-process run (e.g. a run
    that raises before on_sync_done would otherwise see the prior success).

    Args:
        enabled(bool): True to activate standalone mode, False to deactivate.
    """
    global _standalone_mode
    _standalone_mode = enabled
    if enabled:
        _standalone_result.clear()


def get_standalone_result(pkgid: str) -> tuple[bool, int | None] | None:
    """Return the recorded standalone sync result for a package, if any.

    Args:
        pkgid(str): Package identifier.

    Returns:
        result(tuple, optional): (success, returncode) tuple, or None if no
            result has been recorded for this pkgid.
    """
    return _standalone_result.get(pkgid)


def get_module(method: str) -> Callable:
    """Return the loaded sync module for the given method name.

    Args:
        method(str): Sync method name (e.g. "rsync", "ftpsync").

    Returns:
        module(Callable): The loaded sync module object.
    """
    import mirror.sync

    return getattr(mirror.sync, method)


def _validate_extra_args(extra_args: dict[str, str]) -> dict[str, str]:
    """Validate caller-supplied SSH metadata for subprocess env use.

    Args:
        extra_args(dict[str, str]): Caller-supplied mapping.

    Returns:
        clean(dict[str, str]): Validated copy with str keys/values.

    Raises:
        ValueError: Keys/values are not strings, key is not allowed, or any
            string contains characters disallowed in subprocess env.
    """
    clean: dict[str, str] = {}
    for k, v in extra_args.items():
        if not isinstance(k, str):
            raise mirror.ConfigurationError(f"extra_args key must be str, got {type(k)!r}")
        if not isinstance(v, str):
            raise mirror.ConfigurationError(f"extra_args value for key {k!r} must be str, got {type(v)!r}")
        if not k:
            raise ValueError("extra_args key must not be empty")
        if "=" in k:
            raise ValueError(f"extra_args key {k!r} must not contain '='")
        if "\x00" in k:
            raise ValueError(f"extra_args key {k!r} must not contain NUL")
        if "\x00" in v:
            raise ValueError(f"extra_args value for key {k!r} must not contain NUL")
        if k not in _ALLOWED_EXTRA_ENV_KEYS:
            raise ValueError(f"extra_args key {k!r} is not allowed")
        clean[k] = v
    return clean


def mark_watchdog_fired(pkgid: str) -> bool:
    """Atomically claim the watchdog kill for this pkgid.

    Args:
        pkgid(str): Package identifier.

    Returns:
        first(bool): True if this is the first time the watchdog fired for
            pkgid since its last sync start; False if already fired.
    """
    with _start_lock:
        if pkgid in _watchdog_fired:
            return False
        _watchdog_fired.add(pkgid)
        return True


def release_watchdog_fired(pkgid: str) -> None:
    """Release a previously-claimed watchdog marker (e.g., on stop_command failure).

    Args:
        pkgid(str): Package identifier.
    """
    with _start_lock:
        _watchdog_fired.discard(pkgid)


def should_kill_for_max_runtime(uptime: float | None, max_runtime_seconds: int) -> bool:
    """Decide whether the watchdog should kill a sync for exceeding max_runtime.

    Args:
        uptime(float, optional): Seconds since the sync started, as reported by
            the worker, or None if the worker did not return uptime info.
        max_runtime_seconds(int): The package's configured cap; 0 disables the
            watchdog.

    Returns:
        kill(bool): True if uptime is known and exceeds the cap.
    """
    if max_runtime_seconds <= 0:
        return False
    if uptime is None:
        return False
    return uptime > max_runtime_seconds


def start(package: "mirror.structure.Package", trigger: str = "auto", extra_args: dict[str, str] | None = None) -> None:
    """Start sync for a package.

    Rejects if a sync for the same pkgid is already in progress.

    Args:
        package(mirror.structure.Package): Package to sync.
        trigger(str): Source of the trigger ("auto", "manual", etc.).
        extra_args(dict[str, str], optional): SSH_ORIGINAL_COMMAND and
            SSH_CONNECTION metadata. Validated before the lock is acquired.
            Cleared from the registry on completion or on scoped launch failure.
            Raises ValueError on bad input (non-str keys/values, empty key,
            '=' or NUL in key, NUL in value, or disallowed key). Raises RuntimeError
            if a sync for this pkgid is already in progress (existing behavior unchanged).

    Raises:
        ValueError: If sync method is unknown or extra_args is invalid.
        RuntimeError: If a sync for this pkgid is already in progress.
    """
    import mirror.config
    import mirror.logger
    import mirror.sync

    method = package.synctype
    if method not in methods:
        raise ValueError(f"Unknown sync method: {method}")

    # Validate before acquiring the lock so bad input never touches shared state.
    clean: dict[str, str] = _validate_extra_args(extra_args) if extra_args is not None else {}

    pkgid = package.pkgid
    registered_extra_args = False
    with mirror.config._reload_state_lock, _start_lock:
        # The already-in-progress rejection must stay OUTSIDE the cleanup
        # try below (must not flip the live sync to ERROR or touch its state).
        if package.is_syncing():
            raise RuntimeError(f"Package {pkgid} sync already in progress")
        # Evict stale state from a previous sync BEFORE anything can fail,
        # preserving the pre-restructure guarantee that even a failed start
        # never leaves stale _extra_args / _watchdog_fired behind. Must stay
        # below the is_syncing() check (must not touch a live sync's state).
        _extra_args.pop(pkgid, None)
        _watchdog_fired.discard(pkgid)
        start_time = time.time()
        try:
            # Create the per-sync logger and record its path BEFORE
            # set_status("SYNC"): the MASTER.PACKAGE_STATUS_UPDATE.POST
            # listener runs asynchronously and snapshots the package for
            # status.json / stat.json / plug-in outputs, so runninglog must
            # already be assigned when the event fires. create_logger must
            # NOT move above the is_syncing() check: it closes and replaces
            # the handlers of an in-flight sync's logger.
            pkg_logger = mirror.logger.create_logger(pkgid, start_time)
            log_path = mirror.logger.get_log_path(pkg_logger)
            if log_path is not None:
                package.statusinfo.runninglog = str(log_path)
            package.set_status("SYNC")
        except Exception:
            lg = mirror.logger.get(pkgid)
            if lg and lg.handlers:
                try:
                    mirror.logger.close_logger(lg)
                except Exception as exc:
                    mirror.log.error(f"start({pkgid}): close_logger failed: {exc}", exc_info=mirror.debug)
            package.statusinfo.runninglog = None
            if package.status == "ERROR":
                package.set_status("ERROR", new_attempt=True)
            else:
                package.set_status("ERROR")
            raise
        launch = object()
        _preparing[pkgid] = launch
        if clean:
            _extra_args[pkgid] = clean
            registered_extra_args = True

    started = False
    try:
        if log_path is not None:
            mirror.config.save_stat_data()
        mirror.log.info(f"Starting sync for {package.name} ({method})")
        pkg_logger.info(f"Starting sync for {package.name} ({method})")
        pkg_logger.info(f"Time: {time.ctime(start_time)}")
        pkg_logger.info(f"Trigger: {trigger}")

        import mirror.plugin

        sync_record = mirror.plugin.get_record(method)
        if sync_record is None or sync_record.execute is None:
            raise RuntimeError(f"Sync plug-in '{method}' has no execute callable")

        def _runner() -> None:
            try:
                sync_record.execute(package, pkg_logger, trigger)
            except Exception as exc:
                pkg_logger.error(f"Unhandled exception in sync runner for {pkgid}: {exc}", exc_info=mirror.debug)
                # If execute() failed before worker delegation, on_sync_done
                # will not be called by the worker; ensure cleanup here too.
                try:
                    on_sync_done(pkgid, success=False, returncode=None)
                except Exception as cleanup_error:
                    pkg_logger.error(
                        f"Completion cleanup failed for {pkgid}: {cleanup_error}",
                        exc_info=mirror.debug,
                    )
            finally:
                # Belt-and-suspenders: guarantee cleanup even if on_sync_done
                # itself raised (discard/pop are idempotent).
                with _start_lock:
                    if _preparing.get(pkgid) is launch:
                        del _preparing[pkgid]
                        _extra_args.pop(pkgid, None)
                        _watchdog_fired.discard(pkgid)

        thread = Thread(target=_runner, daemon=True)
        thread.start()
        started = True
    finally:
        if not started:
            with mirror.config._reload_state_lock, _start_lock:
                _preparing.pop(pkgid, None)
                pkg_logger = mirror.logger.get(pkgid)
                if pkg_logger and pkg_logger.handlers:
                    try:
                        mirror.logger.close_logger(pkg_logger)
                    except Exception as exc:
                        mirror.log.error(f"start({pkgid}): close_logger failed: {exc}", exc_info=mirror.debug)
                package.statusinfo.runninglog = None
                package.set_status("ERROR")
                if registered_extra_args:
                    _extra_args.pop(pkgid, None)
                _watchdog_fired.discard(pkgid)


def get_extra_args(pkgid: str) -> dict[str, str]:
    """Return a shallow copy of the extra_args registered for an in-flight sync, or empty.

    Args:
        pkgid(str): Package ID.

    Returns:
        extra_args(dict[str, str]): Copy of the stored mapping (empty if none).
    """
    with _start_lock:
        return dict(_extra_args.get(pkgid, {}))


def cleanup_orphan(pkgid: str, synctype: str | None = None) -> None:
    """Clean up a lost job under the reload state lock without reporting completion.

    Args:
        pkgid: Package whose worker job is no longer running.
        synctype: Original sync method, if the package is still configured.

    Returns:
        None.
    """
    if synctype is None or synctype == "ftpsync":
        from mirror.sync.ftpsync import cleanup_workdirs

        try:
            cleanup_workdirs(pkgid, mirror.log)
        except OSError as exc:
            mirror.log.warning("Cannot clean up ftpsync directories for %s: %s", pkgid, exc)
    with _start_lock:
        _extra_args.pop(pkgid, None)
        _watchdog_fired.discard(pkgid)


def on_sync_done(pkgid: str, success: bool, returncode: int | None) -> None:
    """Handle sync completion: log result, call per-module hook, update package status.

    Args:
        pkgid(str): Package identifier.
        success(bool): Whether the sync succeeded.
        returncode(int, optional): Process return code, or None if unavailable.
    """
    import mirror.config
    import mirror.sync

    if _standalone_mode:
        _standalone_result[pkgid] = (success, returncode)
        try:
            package = mirror.packages.get(pkgid)
            import mirror.plugin

            record = mirror.plugin.get_record(package.synctype) if package else None
            hook = getattr(record, "on_sync_done", None) if record else None
            if hook and package:
                hook(package, mirror.log, success, returncode)
        except Exception as exc:
            mirror.log.warning(f"standalone on_sync_done cleanup failed: {exc}", exc_info=mirror.debug)
        return

    with mirror.config._reload_state_lock:
        package = mirror.packages.get(pkgid)
        pkglogger = mirror.logger.get(pkgid)

        if package is not None and not mirror.logger.exists(pkgid) and package.statusinfo.runninglog:
            try:
                mirror.logger.reattach_logger(
                    pkglogger, Path(package.statusinfo.runninglog), pkgid
                )
            except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
                mirror.log.warning(f"on_sync_done({pkgid}): reattach failed: {exc}")

        if package is None:
            # A removed job may finish after the reload stop deadline.
            cleanup_orphan(pkgid)
            mirror.log.warning(
                f"on_sync_done({pkgid}): package no longer in config "
                "(likely removed via reload); cleaning up sync state without status update"
            )
            if pkglogger and pkglogger.handlers:
                try:
                    mirror.logger.close_logger(pkglogger)
                except Exception as exc:
                    mirror.log.error(f"on_sync_done({pkgid}): close_logger failed: {exc}", exc_info=mirror.debug)
            return

        # Stale/duplicate completion: the package already left SYNC. This happens
        # when the daemon reconciliation gave up and marked the package ERROR
        # (e.g. the worker restarted and the notification arrived too late), or
        # when a duplicate notification is delivered. Do NOT overwrite the
        # already-resolved status; just drop the in-flight bookkeeping so the
        # next scheduled sync starts clean.
        if not package.is_syncing():
            mirror.log.warning(
                f"on_sync_done({pkgid}): package no longer in SYNC "
                f"(status={package.status}); ignoring stale completion notification"
            )
            with _start_lock:
                _extra_args.pop(pkgid, None)
                _watchdog_fired.discard(pkgid)
            return

        if success:
            pkglogger.info("Sync done successfully")
            pkglogger.info(f"Returncode: {returncode}")
        else:
            pkglogger.error("Sync failed")
            pkglogger.error(f"Returncode: {returncode}")

        # Call plugin-specific on_sync_done if defined
        import mirror.plugin

        sync_record = mirror.plugin.get_record(package.synctype)
        on_done_hook = getattr(sync_record, "on_sync_done", None) if sync_record else None
        if on_done_hook is not None:
            try:
                on_done_hook(package, pkglogger, success, returncode)
            except Exception as e:
                pkglogger.error(f"Plugin on_sync_done failed: {e}", exc_info=mirror.debug)

        # close_logger compresses the file (when gzip is enabled) and returns the
        # final on-disk path. We must record THAT path in stat.json, not the
        # pre-compression path from get_log_path which no longer exists after gzip.
        logpath = mirror.logger.close_logger(pkglogger)
        package.lastsync = time.time()
        package.statusinfo.runninglog = None
        package.set_status("ACTIVE" if success else "ERROR", logfile=logpath)

        with _start_lock:
            _extra_args.pop(pkgid, None)
            _watchdog_fired.discard(pkgid)


def execute(package: "mirror.structure.Package", logger: logging.Logger, trigger: str = "auto") -> None:
    """Module-level execute placeholder; sync modules override this."""
