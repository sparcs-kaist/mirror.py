import mirror
import mirror.config
import mirror.logger
import mirror.socket.worker
import mirror.sync
from mirror.structure import Package

from ._npm_registry import REGISTRY
from ._npm_state import Progress, Settings

import logging
import sys
from dataclasses import asdict, replace


def build_command(package: Package, hostname: str, max_runtime: int, mode: str = "sync") -> list[str]:
    """Build the private npm worker command without accessing the filesystem.

    Args:
        package: Configured npm package.
        hostname: Public DNS name of this mirror.
        max_runtime: Global watchdog limit in seconds, zero when disabled.
        mode: Scheduled synchronization or manual maintenance.

    Returns:
        Arguments for the current Python interpreter.
    """
    settings = Settings.from_package(package, hostname)
    if mode not in ("sync", "refresh", "verify"):
        raise ValueError("Invalid npm mode")
    return [
        sys.executable, "-m", "mirror", "worker-execute", "npm",
        "--dst", str(settings.dst), "--hostname", hostname, "--href", package.href,
        "--concurrency", str(settings.concurrency),
        "--scan-interval", str(settings.scan_interval),
        "--syncrate", str(max(0, package.syncrate)),
        "--max-runtime", str(max(0, max_runtime)),
        "--mode", mode,
    ]


def _persist(package: Package, state: Progress) -> None:
    previous = package.statusinfo.npm
    package.statusinfo.npm = asdict(state)
    try:
        if not mirror.config.save_stat_data():
            raise OSError("Failed to persist npm checkpoint")
    except Exception:
        package.statusinfo.npm = previous
        raise


def _start_checkpoint(package: Package, settings: Settings) -> dict:
    with mirror.config._reload_state_lock:
        current = mirror.packages.get(package.pkgid)
        if (current is None or not current.is_syncing() or current.synctype != "npm"
                or package.timestamp != current.timestamp
                or settings != Settings.from_package(current, mirror.conf.hostname)):
            raise RuntimeError("npm job was superseded before delegation")
        state = Progress.start(settings, current.statusinfo.npm)
        _persist(current, state)
        return {"run_id": state.run_id, "state": asdict(state)}


def acknowledge_checkpoint(package: Package, checkpoint: dict) -> None:
    """Persist one worker batch under the reload lock and respond outside it.

    Args:
        package: Active job observed by the master loop.
        checkpoint: Pending run ID, batch number and complete progress record.

    Returns:
        None. The worker retries delivery after a lost acknowledgement.
    """
    run_id, batch = checkpoint["run_id"], checkpoint["batch"]
    accepted = False
    try:
        with mirror.config._reload_state_lock:
            if (mirror.packages.get(package.pkgid) is not package or not package.is_syncing()
                    or package.synctype != "npm" or not package.statusinfo.npm):
                raise ValueError("Inactive npm job")
            current = Progress.load(package.statusinfo.npm)
            incoming = Progress.load(checkpoint["state"])
            settings = Settings.from_package(package, mirror.conf.hostname)
            if (run_id != current.run_id or incoming.run_id != run_id
                    or incoming.identity != current.identity or incoming.identity != settings.identity
                    or incoming.publication != current.publication or incoming.publication != settings.publication
                    or type(batch) is not int or batch <= 0):
                raise ValueError("Stale npm checkpoint")
            incoming.batch = batch
            if batch == current.batch + 1:
                _persist(package, incoming)
            elif current != incoming:
                raise ValueError("Out-of-order npm checkpoint")
            accepted = True
    except (KeyError, OSError, TypeError, ValueError) as exc:
        mirror.log.error(f"Rejected npm checkpoint for {package.pkgid}: {exc}")
    mirror.socket.worker.ack_npm_checkpoint(package.pkgid, run_id, batch, accepted)


def execute(package: Package, logger: logging.Logger, trigger: str = "auto") -> None:
    """Validate the configured mirror and delegate the job to the worker.

    Args:
        package: Configured npm package.
        logger: Package session logger.
        trigger: Scheduler, push or standalone trigger.

    Returns:
        None. Worker completion reports the result after successful delegation.
    """
    try:
        mode = "sync"
        if trigger == "standalone":
            options = package.settings.options.copy()
            mode = options.pop("mode", "")
            if mode not in ("verify", "refresh"):
                raise ValueError("npm standalone requires mode=verify or mode=refresh")
            package = replace(package, settings=replace(package.settings, options=options))
        hostname = mirror.conf.hostname
        command = build_command(package, hostname, mirror.conf.max_runtime_seconds, mode)
        settings = Settings.from_package(package, hostname)
        checkpoint = _start_checkpoint(package, settings) if mode == "sync" else None
        logger.info(f"Starting npm {mode} for {package.pkgid} at {settings.base}")
        mirror.socket.worker.execute_command(
            job_id=package.pkgid,
            sync_method="npm",
            commandline=command,
            env={},
            uid=mirror.conf.uid,
            gid=mirror.conf.gid,
            log_path=mirror.logger.get_log_path(logger),
            npm_checkpoint=checkpoint,
        )
    except Exception as exc:
        logger.error(f"npm sync for {package.pkgid} failed: {exc}", exc_info=mirror.debug)
        mirror.sync.on_sync_done(package.pkgid, success=False, returncode=None)


def run_worker(dst: str, hostname: str, href: str, concurrency: int, scan_interval: int, syncrate: int, max_runtime: int, mode: str) -> None:
    """Run the npm engine as the configured worker identity.

    Args:
        dst: Dedicated destination directory.
        hostname: Public DNS name.
        href: Public web path.
        concurrency: Combined HTTP request limit.
        scan_interval: Target duration of a rolling scan in seconds.
        syncrate: Scheduled interval in seconds.
        max_runtime: Global watchdog limit in seconds.
        mode: Sync, verify or refresh.

    Returns:
        None on success.
    """
    from ._npm_engine import run

    settings = Settings.parse(REGISTRY, dst, hostname, href, {
        "concurrency": concurrency, "scan_interval": f"PT{scan_interval}S",
    })
    run(settings, syncrate, max_runtime, mode)


def plugin() -> "mirror.plugin.PluginRecord":
    """Register the npm sync method.

    Returns:
        The built-in npm plug-in record.
    """
    return mirror.plugin.sync_plugin(name="npm", execute=execute)
