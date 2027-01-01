import mirror
import mirror.socket.worker
import mirror.structure
import mirror.sync

import logging


def execute(package: mirror.structure.Package, pkg_logger: logging.Logger, trigger: str = "auto") -> None:
    """Sync package using bandersnatch

    Args:
        package(mirror.structure.Package): Package object
        pkg_logger(logging.Logger): Logger object for this sync session
    """
    pkg_logger.info(f"Starting sync.bandersnatch for {package.name}")

    try:
        command = ["bandersnatch", "mirror"]

        log_path = None
        for handler in pkg_logger.handlers:
            if isinstance(handler, logging.FileHandler):
                log_path = handler.baseFilename
                break

        pkg_logger.info("Delegating bandersnatch sync to worker")
        mirror.socket.worker.execute_command(
            job_id=package.pkgid,
            sync_method="bandersnatch",
            commandline=command,
            env={},
            uid=mirror.conf.uid,
            gid=mirror.conf.gid,
            log_path=log_path,
        )

    except Exception as e:
        pkg_logger.error(f"bandersnatch sync for {package.pkgid} failed: {e}", exc_info=mirror.debug)
        mirror.sync.on_sync_done(package.pkgid, success=False, returncode=None)


def plugin() -> "mirror.plugin.PluginRecord":
    """Entry-point factory for the bandersnatch plug-in."""
    from mirror.plugin import sync_plugin

    return sync_plugin(name="bandersnatch", execute=execute)
