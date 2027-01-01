import mirror
import mirror.config
import mirror.event
import mirror.logger
import mirror.socket.worker
import mirror.sync
from mirror.structure import Config, Package, Packages

from . import _npm_checkpoint as channel
from ._npm_registry import REGISTRY
from ._npm_state import Progress, Settings

import logging
import sys
import threading
from dataclasses import asdict, replace
from pathlib import Path

import click


# Accessed only under the master reload lock. Each run owns its own stop signal.
_monitors: dict[tuple[str, str], threading.Event] = {}


def build_command(package: Package, hostname: str, max_runtime: int, mode: str = "sync", run_dir: Path | None = None) -> list[str]:
    """Build the private npm worker command without accessing the filesystem.

    Args:
        package: Configured npm package.
        hostname: Public DNS name of this mirror.
        max_runtime: Global watchdog limit in seconds, zero when disabled.
        mode: Scheduled synchronization or manual maintenance.
        run_dir: Private exchange directory for a scheduled job.

    Returns:
        Arguments for the current Python interpreter.
    """
    settings = Settings.from_package(package, hostname)
    if mode not in ("sync", "refresh", "verify"):
        raise ValueError("Invalid npm mode")
    if (mode == "sync") != (run_dir is not None):
        raise ValueError("Only scheduled npm jobs require a run directory")
    return [
        sys.executable, "-m", "mirror.sync._npm_engine",
        *(["--run-dir", str(run_dir)] if run_dir else []),
        "--dst", str(settings.dst), "--hostname", hostname, "--href", package.href,
        "--concurrency", str(settings.concurrency),
        "--scan-interval", str(settings.scan_interval),
        "--syncrate", str(max(0, package.syncrate)),
        "--max-runtime", str(max(0, max_runtime)),
        "--mode", mode,
    ]


def _saved(package: Package) -> dict | None:
    return (package.statusinfo.sync_state or {}).get("npm")


def _persist(package: Package, state: Progress) -> None:
    previous = package.statusinfo.sync_state
    package.statusinfo.sync_state = {"npm": asdict(state)}
    try:
        if not mirror.config.save_stat_data():
            raise OSError("Failed to persist npm checkpoint")
    except Exception:
        package.statusinfo.sync_state = previous
        raise


def _start_checkpoint(package: Package, settings: Settings) -> Progress:
    with mirror.config._reload_state_lock:
        current = mirror.packages.get(package.pkgid)
        if (current is None or not current.is_syncing() or current.synctype != "npm"
                or package.timestamp != current.timestamp
                or settings != Settings.from_package(current, mirror.conf.hostname)):
            raise RuntimeError("npm job was superseded before delegation")
        state = Progress.start(settings, _saved(current))
        _persist(current, state)
        return state


def _save_checkpoint(package: Package, checkpoint: dict) -> None:
    """Persist a validated batch, accepting exact retries after a lost reply."""
    run_id, batch = checkpoint["run_id"], checkpoint["batch"]
    with mirror.config._reload_state_lock:
        saved = _saved(package)
        if (mirror.packages.get(package.pkgid) is not package or not package.is_syncing()
                or package.synctype != "npm" or not saved):
            raise ValueError("Inactive npm job")
        current = Progress.load(saved)
        incoming = Progress.load(checkpoint["state"])
        settings = Settings.from_package(package, mirror.conf.hostname)
        if (run_id != current.run_id or incoming.run_id != run_id
                or incoming.identity != current.identity or incoming.identity != settings.identity
                or incoming.publication != current.publication or incoming.publication != settings.publication
                or type(batch) is not int or batch <= 0 or batch != incoming.batch):
            raise ValueError("Stale npm checkpoint")
        if batch == current.batch + 1:
            _persist(package, incoming)
        elif current != incoming:
            raise ValueError("Out-of-order npm checkpoint")


def _monitor(pkgid: str, run_id: str, path: Path, stop: threading.Event) -> None:
    """Process one outstanding request at a time until the original run ends."""
    rejected = False
    try:
        while not stop.wait(0.1):
            with mirror.config._reload_state_lock:
                package = mirror.packages.get(pkgid)
                if (not package or package.synctype != "npm" or not package.is_syncing()
                        or (_saved(package) or {}).get("run_id") != run_id):
                    break
                uid, gid = mirror.conf.uid, mirror.conf.gid
            if rejected:
                # Keep the negative response until exit. Never retry a failed save
                # while the subprocess is still consuming its rejection.
                continue
            try:
                pending = channel.read_pending(path, uid, gid)
            except (OSError, ValueError) as exc:
                mirror.log.error(f"Invalid npm checkpoint channel for {pkgid}: {exc}")
                break
            if pending is None:
                continue

            # Only the daemon decides that a missing job has been lost. Keep
            # the request intact while the worker is unavailable or restarting.
            try:
                progress = mirror.socket.worker.get_progress(pkgid)
            except (OSError, RuntimeError, TypeError, ValueError):
                progress = None
            if not isinstance(progress, dict) or progress.get("syncing") is not True:
                stop.wait(1)
                continue

            with mirror.config._reload_state_lock:
                # A reload can replace the package while the RPC is in flight.
                current = mirror.packages.get(pkgid)
                if not current or (_saved(current) or {}).get("run_id") != run_id:
                    break
                try:
                    _save_checkpoint(current, pending)
                    accepted = True
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    mirror.log.error(f"Rejected npm checkpoint for {pkgid}: {exc}")
                    accepted = False
            try:
                channel.acknowledge(path, run_id, pending["batch"], accepted, gid)
            except OSError as exc:
                mirror.log.error(f"Cannot acknowledge npm checkpoint for {pkgid}: {exc}")
                break
            rejected = not accepted
        channel.cleanup(path)
    except (OSError, ValueError) as exc:
        mirror.log.error(f"Cannot close npm checkpoint channel for {pkgid}: {exc}")
    finally:
        with mirror.config._reload_state_lock:
            _monitors.pop((pkgid, run_id), None)


def _watch(pkgid: str, run_id: str, path: Path) -> None:
    """Attach exactly one master-side monitor for this npm run."""
    with mirror.config._reload_state_lock:
        key = (pkgid, run_id)
        if key in _monitors:
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=_monitor, args=(pkgid, run_id, path, stop),
            name=f"npm-checkpoint-{pkgid}", daemon=True,
        )
        _monitors[key] = stop
        try:
            thread.start()
        except RuntimeError:
            del _monitors[key]
            raise


def _resume() -> None:
    """Reattach to active runs at master startup without blocking on worker RPC."""
    if mirror.plugin.get_record("npm") is None:
        return
    # Each run is persisted before its directory is created and before launch.
    # Only exchanges belonging to recorded active runs can be resumed.
    stale = channel.existing_runs()
    for package in mirror.packages.values():
        if package.synctype != "npm" or not package.is_syncing():
            continue
        saved = _saved(package)
        if saved:
            try:
                run_id = Progress.load(saved).run_id
                path = channel.run_path(package.pkgid, run_id)
                if path in stale:
                    stale.remove(path)
                    _watch(package.pkgid, run_id, path)
            except (OSError, RuntimeError, ValueError) as exc:
                mirror.log.error(f"Cannot resume npm checkpoint for {package.pkgid}: {exc}")
    # A job removed while the master was offline has no one to acknowledge
    # its next request. Closing its channel lets it fail instead of hanging.
    for path in stale:
        try:
            channel.cleanup(path)
        except (OSError, ValueError) as exc:
            mirror.log.warning(f"Cannot remove stale npm exchange {path.name}: {exc}")


def _setup() -> None:
    mirror.event.on("MASTER.INIT.PRE", _resume)


def _on_done(package: Package, logger: logging.Logger, success: bool, returncode: int | None) -> None:
    """Signal cleanup without waiting for a thread while holding the reload lock."""
    with mirror.config._reload_state_lock:
        saved = _saved(package)
        if saved:
            stop = _monitors.get((package.pkgid, saved["run_id"]))
            if stop is not None:
                stop.set()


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
        settings = Settings.from_package(package, hostname)
        run_dir = None
        if mode == "sync":
            state = _start_checkpoint(package, settings)
            run_dir = channel.create(package.pkgid, asdict(state), mirror.conf.uid, mirror.conf.gid)
            try:
                _watch(package.pkgid, state.run_id, run_dir)
            except Exception:
                channel.cleanup(run_dir)
                raise
        command = build_command(package, hostname, mirror.conf.max_runtime_seconds, mode, run_dir)
        logger.info(f"Starting npm {mode} for {package.pkgid} at {settings.base}")
        mirror.socket.worker.execute_command(
            job_id=package.pkgid,
            sync_method="npm",
            commandline=command,
            env={},
            uid=mirror.conf.uid,
            gid=mirror.conf.gid,
            log_path=mirror.logger.get_log_path(logger),
        )
    except Exception as exc:
        logger.error(f"npm sync for {package.pkgid} failed: {exc}", exc_info=mirror.debug)
        mirror.sync.on_sync_done(package.pkgid, success=False, returncode=None)


def run_worker(dst: str, hostname: str, href: str, concurrency: int, scan_interval: int, syncrate: int, max_runtime: int, mode: str, run_dir: Path | None = None) -> None:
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
        run_dir: Master-provisioned checkpoint directory for scheduled jobs.

    Returns:
        None on success.
    """
    from ._npm_engine import run

    settings = Settings.parse(REGISTRY, dst, hostname, href, {
        "concurrency": concurrency, "scan_interval": f"PT{scan_interval}S",
    })
    run(settings, syncrate, max_runtime, mode, run_dir)


@click.command("npm", no_args_is_help=True)
@click.option("--run-dir", type=click.Path(path_type=Path))
@click.option("--dst", required=True)
@click.option("--hostname", required=True)
@click.option("--href", required=True)
@click.option("--concurrency", type=click.IntRange(1, 64), required=True)
@click.option("--scan-interval", type=click.IntRange(min=1), required=True)
@click.option("--syncrate", type=click.IntRange(min=0), required=True)
@click.option("--max-runtime", type=click.IntRange(min=0), required=True)
@click.option("--mode", type=click.Choice(["sync", "verify", "refresh"]), required=True)
def npm_cmd(dst: str, hostname: str, href: str, concurrency: int, scan_interval: int, syncrate: int, max_runtime: int, mode: str, run_dir: Path | None = None) -> None:
    """Synchronize or verify a static public npm mirror."""
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s # %(message)s")
    try:
        run_worker(dst, hostname, href, concurrency, scan_interval, syncrate, max_runtime, mode, run_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


def _validate_settings(package: Package, packages: Packages, hostname: str) -> None:
    settings = Settings.from_package(package, hostname)
    settings.check_destinations(
        (other.pkgid, other.settings.dst) for other in packages.values() if other is not package
    )


def _prepare_standalone(config: str | None, pkgid: str | None, cfg: dict) -> Config:
    """Resolve a maintenance job from a configured package and explicit mode."""
    if not config or pkgid is None:
        raise click.UsageError("npm maintenance requires --config and --id")
    settings = cfg["settings"]
    if settings["src"] is not None or settings["dst"] is not None:
        raise click.UsageError("npm maintenance uses the configured source and destination")
    opts = settings["options"]
    if opts.keys() != {"mode"} or opts["mode"] not in ("verify", "refresh"):
        raise click.UsageError("npm maintenance requires --option mode=verify or mode=refresh")
    try:
        data = mirror.config._read_config(Path(config))
        selected = data["packages"][pkgid]
        if selected["synctype"] != "npm" or selected["id"] != pkgid:
            raise ValueError("expected an npm package matching --id")
        conf = Config.load_from_dict(data)
        source = selected["settings"]
        options = source.get("options", {})
        parsed = Settings.parse(source["src"], source["dst"], conf.hostname, selected["href"], options)
        parsed.check_destinations(
            (key, value["settings"]["dst"]) for key, value in data["packages"].items() if key != pkgid
        )
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise click.UsageError(f"Invalid npm maintenance configuration: {exc}") from exc
    cfg["href"] = selected["href"]
    settings.update(src=source["src"], dst=source["dst"], options={**options, **opts})
    return conf


SYNC_HOOKS = mirror.sync.BuiltinHooks(
    validate_settings=_validate_settings,
    standalone=_prepare_standalone,
    private_state=True,
)


def plugin() -> "mirror.plugin.PluginRecord":
    """Register the npm sync method.

    Returns:
        The built-in npm plug-in record.
    """
    return mirror.plugin.sync_plugin(name="npm", execute=execute, setup=_setup, on_sync_done=_on_done)
