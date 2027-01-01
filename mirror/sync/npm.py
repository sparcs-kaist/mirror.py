import mirror
import mirror.config
import mirror.logger
import mirror.socket.worker
import mirror.sync
from mirror.structure import Config, Package, Packages

from ._npm_registry import REGISTRY
from ._npm_state import Progress, Settings

import logging
import sys
from dataclasses import asdict, replace
from pathlib import Path

import click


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
    previous = package.statusinfo.sync_state
    package.statusinfo.sync_state = {"npm": asdict(state)}
    try:
        if not mirror.config.save_stat_data():
            raise OSError("Failed to persist npm checkpoint")
    except Exception:
        package.statusinfo.sync_state = previous
        raise


def _start_checkpoint(package: Package, settings: Settings) -> dict:
    with mirror.config._reload_state_lock:
        current = mirror.packages.get(package.pkgid)
        if (current is None or not current.is_syncing() or current.synctype != "npm"
                or package.timestamp != current.timestamp
                or settings != Settings.from_package(current, mirror.conf.hostname)):
            raise RuntimeError("npm job was superseded before delegation")
        state = Progress.start(settings, current.statusinfo.sync_state.get("npm"))
        _persist(current, state)
        return {"run_id": state.run_id, "state": asdict(state)}


def _save_checkpoint(package: Package, checkpoint: dict) -> bool:
    """Persist a validated batch, accepting exact retries after a lost reply."""
    run_id, batch = checkpoint["run_id"], checkpoint["batch"]
    with mirror.config._reload_state_lock:
        if (mirror.packages.get(package.pkgid) is not package or not package.is_syncing()
                or package.synctype != "npm" or not package.statusinfo.sync_state.get("npm")):
            raise ValueError("Inactive npm job")
        current = Progress.load(package.statusinfo.sync_state["npm"])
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
        return True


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
            checkpoint=checkpoint,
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


@click.command("npm", no_args_is_help=True)
@click.option("--dst", required=True)
@click.option("--hostname", required=True)
@click.option("--href", required=True)
@click.option("--concurrency", type=click.IntRange(1, 64), required=True)
@click.option("--scan-interval", type=click.IntRange(min=1), required=True)
@click.option("--syncrate", type=click.IntRange(min=0), required=True)
@click.option("--max-runtime", type=click.IntRange(min=0), required=True)
@click.option("--mode", type=click.Choice(["sync", "verify", "refresh"]), required=True)
def npm_cmd(dst: str, hostname: str, href: str, concurrency: int, scan_interval: int, syncrate: int, max_runtime: int, mode: str) -> None:
    """Synchronize or verify a static public npm mirror."""
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s # %(message)s")
    try:
        run_worker(dst, hostname, href, concurrency, scan_interval, syncrate, max_runtime, mode)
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
    worker_command=npm_cmd,
    checkpoint=_save_checkpoint,
)


def plugin() -> "mirror.plugin.PluginRecord":
    """Register the npm sync method.

    Returns:
        The built-in npm plug-in record.
    """
    return mirror.plugin.sync_plugin(name="npm", execute=execute)
