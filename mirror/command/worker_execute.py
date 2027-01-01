"""CLI group for standalone worker-side sync commands."""

from pathlib import Path
from typing import Optional

import click


class _NonEmptyPath(click.Path):
    """Click path type that rejects empty and whitespace-only values."""

    def convert(self, value, param, ctx):
        if not isinstance(value, str) or not value.strip():
            self.fail("path must not be empty", param, ctx)
        return super().convert(value, param, ctx)


def _validate_non_empty_source(src: str) -> str:
    """Return a non-empty source string or raise a Click usage error."""
    if not isinstance(src, str) or not src.strip():
        raise click.UsageError("--src must not be empty")
    return src


@click.group("worker-execute")
def worker_execute_group() -> None:
    """Standalone worker-side syncs that run without the daemon."""


@worker_execute_group.command("npm", no_args_is_help=True)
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
    import logging

    from mirror.sync.npm import run_worker

    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s # %(message)s")
    try:
        run_worker(dst, hostname, href, concurrency, scan_interval, syncrate, max_runtime, mode)
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@worker_execute_group.command("ubuntu", no_args_is_help=True)
@click.option(
    "--src", required=True, type=str,
    help="rsync source URL or path (e.g. rsync://kr.archive.ubuntu.com/ubuntu).",
)
@click.option(
    "--dst", required=True,
    type=_NonEmptyPath(file_okay=False, path_type=Path),
    help="Local destination directory.",
)
@click.option(
    "--trace/--no-trace", default=True, show_default=True,
    help="Write <dst>/project/trace/<hostname> on success.",
)
@click.option(
    "--trace-hostname", default=None,
    help="Override the hostname used for the trace filename "
         "(default: socket.getfqdn()).",
)
@click.option(
    "--extra-rsync-arg", "extra_rsync_args", multiple=True, metavar="ARG",
    help="Extra arg appended to BOTH rsync stages. Repeatable.",
)
@click.option(
    "--stage1-exclude", "stage1_excludes", multiple=True, metavar="PATTERN",
    help="Exclude pattern for stage 1 (metadata-free pass). Repeatable. "
         "If provided, overrides the built-in defaults.",
)
def ubuntu_cmd(
    src: str,
    dst: Path,
    trace: bool,
    trace_hostname: Optional[str],
    extra_rsync_args: tuple[str, ...],
    stage1_excludes: tuple[str, ...],
) -> None:
    """Two-stage Ubuntu archive sync: data first, then metadata + delete."""
    import mirror.sync.ubuntu
    from mirror.sync.ubuntu import UBUNTU_STAGE1_EXCLUDES
    src = _validate_non_empty_source(src)
    excludes = tuple(stage1_excludes) if stage1_excludes else UBUNTU_STAGE1_EXCLUDES
    mirror.sync.ubuntu.run_standalone(
        src=src,
        dst=dst,
        trace=trace,
        trace_hostname=trace_hostname,
        extra_rsync_args=tuple(extra_rsync_args),
        stage1_excludes=excludes,
    )


@worker_execute_group.command("jigdo", no_args_is_help=True)
@click.option(
    "--src", required=True, type=str,
    help="rsync source URL or path for the Debian CD jigdo tree.",
)
@click.option(
    "--dst", required=True,
    type=_NonEmptyPath(file_okay=False, path_type=Path),
    help="Local destination directory (the data/ root).",
)
@click.option(
    "--jigdo-file", "jigdo_file", required=True, type=str,
    help="Value for the jigdoFile= line in jigdo-mirror.conf (the jigdo-file command + options).",
)
@click.option(
    "--debian-mirror", "debian_mirror", required=True, type=str,
    help="Value for the debianMirror= line (local Debian package mirror, e.g. file:/mirror/ftp/debian).",
)
@click.option(
    "--jigdo-include", multiple=True, metavar="POSIX_ERE",
    help="POSIX ERE selecting images to regenerate. May be specified once.",
)
@click.option(
    "--jigdo-exclude", multiple=True, metavar="POSIX_ERE",
    help="POSIX ERE excluding images after --jigdo-include. May be specified once.",
)
@click.option(
    "--hostname", default=None, type=str,
    help="Hostname used for AUiP/trace excludes and the trace filename (default: mirror.conf.hostname or socket.getfqdn()).",
)
@click.option(
    "--timeout", default=7200, type=int, show_default=True,
    help="rsync --timeout seconds.",
)
@click.option(
    "--trace/--no-trace", default=True, show_default=True,
    help="Write <dst>/<trace-path>/<hostname> on success.",
)
@click.option(
    "--trace-path", default="project/trace", show_default=True,
    help="Subdirectory under dst for the trace file.",
)
@click.option(
    "--trace-hostname", default=None,
    help="Override the trace filename hostname.",
)
@click.option(
    "--template-exclude", "template_excludes", multiple=True, metavar="PATTERN",
    help="Extra rsync exclude for phase 1 (template sync). Repeatable. Defaults to *.iso when none given.",
)
@click.option(
    "--final-include", "final_includes", multiple=True, metavar="PATTERN",
    help="rsync include pattern for the final ISO pull. Repeatable. Defaults to businesscard/netinst/i386 patterns when none given.",
)
@click.option(
    "--extra-rsync-arg", "extra_rsync_args", multiple=True, metavar="ARG",
    help="Extra arg appended to both rsync phases. Repeatable.",
)
@click.option(
    "--rsync-bin", default="rsync", show_default=True,
    help="rsync executable.",
)
@click.option(
    "--jigdo-mirror-bin", default="jigdo-mirror", show_default=True,
    help="jigdo-mirror executable.",
)
def jigdo_cmd(
    src: str,
    dst: Path,
    jigdo_file: str,
    debian_mirror: str,
    jigdo_include: tuple[str, ...],
    jigdo_exclude: tuple[str, ...],
    hostname: Optional[str],
    timeout: int,
    trace: bool,
    trace_path: str,
    trace_hostname: Optional[str],
    template_excludes: tuple[str, ...],
    final_includes: tuple[str, ...],
    extra_rsync_args: tuple[str, ...],
    rsync_bin: str,
    jigdo_mirror_bin: str,
) -> None:
    """Debian CD jigdo mirror: rsync templates, regenerate ISOs with jigdo-mirror, then pull a few real ISOs."""
    import mirror.sync.jigdo
    src = _validate_non_empty_source(src)
    if len(jigdo_include) > 1:
        raise click.UsageError("--jigdo-include may only be specified once")
    if len(jigdo_exclude) > 1:
        raise click.UsageError("--jigdo-exclude may only be specified once")
    jigdo_include_value = (
        jigdo_include[0]
        if jigdo_include
        else mirror.sync.jigdo.JIGDO_INCLUDE_DEFAULT
    )
    jigdo_exclude_value = (
        jigdo_exclude[0]
        if jigdo_exclude
        else mirror.sync.jigdo.JIGDO_EXCLUDE_DEFAULT
    )
    template_excludes = tuple(template_excludes) or mirror.sync.jigdo.JIGDO_TEMPLATE_EXCLUDES
    final_includes = tuple(final_includes) or mirror.sync.jigdo.JIGDO_FINAL_INCLUDES
    mirror.sync.jigdo.run_standalone(
        src=src,
        dst=dst,
        jigdo_file=jigdo_file,
        debian_mirror=debian_mirror,
        jigdo_include=jigdo_include_value,
        jigdo_exclude=jigdo_exclude_value,
        hostname=hostname,
        timeout=timeout,
        trace=trace,
        trace_path=trace_path,
        trace_hostname=trace_hostname,
        template_excludes=template_excludes,
        final_includes=final_includes,
        extra_rsync_args=tuple(extra_rsync_args),
        rsync_bin=rsync_bin,
        jigdo_mirror_bin=jigdo_mirror_bin,
    )
