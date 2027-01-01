"""CLI command for running a single sync directly without the daemon."""

import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import click
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.shortcuts import print_formatted_text

if TYPE_CHECKING:
    import mirror.structure

_PATH_REQUIRED_SYNC_TYPES = {"rsync", "ubuntu", "jigdo"}


def _validate_required_sync_paths(synctype: str, src: str | None, dst: str | None) -> None:
    """Reject missing source or destination paths for destructive sync methods."""
    if synctype not in _PATH_REQUIRED_SYNC_TYPES:
        return
    if not isinstance(src, str) or not src.strip():
        raise click.UsageError(f"{synctype} requires a non-empty --src")
    if not isinstance(dst, str) or not dst.strip():
        raise click.UsageError(f"{synctype} requires a non-empty --dst")


def _coerce_scalar(value: str) -> bool | int | str:
    """Coerce a string value to bool, int, or str.

    Converts "true"/"false" (case-insensitive) to bool, optional-leading-minus
    all-digits strings to int, and everything else is returned as str.

    Args:
        value(str): Raw string value to coerce.

    Returns:
        coerced: Bool, int, or str depending on content.
    """
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    # Optional leading minus, then all digits.
    stripped = value.removeprefix("-")
    if stripped.isdigit():
        return int(value)
    return value


def _parse_options(option: tuple, options_json: str | None) -> dict:
    """Parse -o key=value entries and optional JSON override into an options dict.

    Each entry in option must contain "=". Entries of the form "key[]=value" always
    append to a list at options[key] (a single "key[]=v" yields [v]). Entries of the
    form "key=value" set a scalar. Scalar values (including list elements) are coerced:
    "true"/"false" -> bool, all-digits (with optional leading minus) -> int, else str.

    If options_json is given it is parsed as a JSON object and merged over the -o
    result (options_json values take precedence per key).

    Args:
        option(tuple): Sequence of "key=value" or "key[]=value" strings from -o flags.
        options_json(str, optional): JSON object string merged after -o parsing.

    Returns:
        opts(dict): Merged options dictionary.

    Raises:
        click.UsageError: If any entry has no "=" or options_json is not a JSON object.
    """
    opts: dict = {}

    for entry in option:
        if "=" not in entry:
            raise click.UsageError(f"-o entry must be 'key=value' or 'key[]=value', got: {entry!r}")
        eq_pos = entry.index("=")
        raw_key = entry[:eq_pos]
        raw_val = entry[eq_pos + 1 :]

        if raw_key.endswith("[]"):
            key = raw_key[:-2]
            coerced = _coerce_scalar(raw_val)
            existing = opts.get(key)
            if isinstance(existing, list):
                existing.append(coerced)
            else:
                opts[key] = [coerced]
        else:
            opts[raw_key] = _coerce_scalar(raw_val)

    if options_json is not None:
        try:
            parsed = json.loads(options_json)
        except json.JSONDecodeError as exc:
            raise click.UsageError(f"--options-json is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise click.UsageError("--options-json must be a JSON object (dict)")
        opts.update(parsed)

    return opts


def _create_temporary_directory(prefix: str) -> Path:
    """Create a temporary directory owned by the active Click command context."""
    context = click.get_current_context(silent=True)
    if context is None:
        return Path(tempfile.mkdtemp(prefix=prefix))
    return Path(context.with_resource(tempfile.TemporaryDirectory(prefix=prefix)))


def _resolve_state_dir(state_dir: str | None) -> Path:
    """Resolve the directory to use for ephemeral sync state (e.g. ftpsync temp tree).

    If state_dir is given, use it (creating it if needed); raises if not writable.
    Otherwise, if mirror.STATE_PATH exists and is writable, use that. Otherwise,
    create a temporary directory with prefix "mirror_standalone_".

    Args:
        state_dir(str, optional): Explicit path supplied via --state-dir, or None.

    Returns:
        resolved(Path): Writable directory path to use as mirror.STATE_PATH.
    """
    import mirror

    if state_dir is not None:
        p = Path(state_dir)
        p.mkdir(parents=True, exist_ok=True)
        if not os.access(p, os.W_OK):
            raise click.UsageError(f"--state-dir {state_dir!r} is not writable")
        return p

    default = mirror.STATE_PATH
    if default.exists() and os.access(default, os.W_OK):
        return default

    return _create_temporary_directory(prefix="mirror_standalone_")


def _build_minimal_config() -> "mirror.structure.Config":
    """Build a minimal Config instance without any file IO.

    All required Config fields are populated with safe defaults suitable for
    a standalone run. logfolder and webroot are set to a writable temp directory.
    uid and gid are set to the current process owner.

    Returns:
        conf(mirror.structure.Config): Minimal Config instance.
    """
    import mirror.structure

    tmpdir = _create_temporary_directory(prefix="mirror_standalone_conf_")
    return mirror.structure.Config(
        name="standalone",
        hostname=socket.getfqdn(),
        lastsettingmodified=0,
        errorcontinuetime=0,
        logfolder=tmpdir,
        webroot=tmpdir,
        statusfile=tmpdir / "status.json",
        ftpsync=mirror.structure.Config.FTPSync(),
        uid=os.getuid(),
        gid=os.getgid(),
        maintainer={},
        localtimezone="UTC",
        logger={},
    )


def _print_error(message: str) -> None:
    """Print an error message using prompt_toolkit with a plain-text fallback.

    Args:
        message(str): Error message to display.
    """
    try:
        print_formatted_text(FormattedText([("class:error", message)]))
    except (OSError, RuntimeError, TypeError, ValueError):
        print(message, file=sys.stderr)


@click.command("standalone", no_args_is_help=True)
@click.argument("synctype")
@click.option("--src", default=None, help="Sync source URL or path.")
@click.option("--dst", default=None, help="Local destination directory.")
@click.option(
    "-o", "--option", "option", multiple=True, metavar="KEY=VALUE",
    help=(
        "Set a sync option. Use 'key=value' for a scalar or 'key[]=value' "
        "for a list element (repeatable). Scalar values are coerced: "
        "true/false -> bool, digits -> int."
    ),
)
@click.option(
    "--options-json", default=None,
    help="JSON object merged over -o options (takes per-key precedence).",
)
@click.option("--uid", default=None, type=int, help="User ID for the subprocess.")
@click.option("--gid", default=None, type=int, help="Group ID for the subprocess.")
@click.option("--nice", default=0, type=int, help="Niceness value for the subprocess.")
@click.option(
    "--config", default=None,
    help="Path to an existing config.json for global settings (hostname, ftpsync, etc.).",
)
@click.option(
    "--id", "pkgid", default="standalone",
    help="Ad-hoc package ID used internally (default: standalone).",
)
@click.option("--state-dir", default=None, help="Directory for ephemeral sync state.")
def standalone(synctype: str, src: str | None, dst: str | None, option: tuple, options_json: str | None, uid: int | None, gid: int | None, nice: int, config: str | None, pkgid: str, state_dir: str | None) -> None:
    """Run a single sync directly without the daemon.

    SYNCTYPE is the sync method to use (e.g. rsync, ftpsync, lftp, local).
    """
    import mirror
    import mirror.plugin
    import mirror.structure
    import mirror.sync

    # 1. Validate synctype.
    if synctype not in mirror.sync.methods:
        click.echo(
            f"Error: unknown synctype {synctype!r}. "
            f"Available: {', '.join(mirror.sync.methods)}",
            err=True,
        )
        sys.exit(2)

    _validate_required_sync_paths(synctype, src, dst)

    # 2. Build or load config.
    if synctype == "npm":
        from mirror.config import _read_config
        from mirror.sync._npm_state import Settings

        if not config or click.get_current_context().get_parameter_source("pkgid") is click.core.ParameterSource.DEFAULT:
            raise click.UsageError("npm maintenance requires --config and --id")
        if src is not None or dst is not None:
            raise click.UsageError("npm maintenance uses the configured source and destination")
        try:
            data = _read_config(Path(config))
            selected = data["packages"][pkgid]
            if selected["synctype"] != "npm" or selected["id"] != pkgid:
                raise ValueError("expected an npm package matching --id")
            mirror.conf = mirror.structure.Config.load_from_dict(data)
            settings = selected["settings"]
            src, dst = settings["src"], settings["dst"]
            href = selected["href"]
            npm_settings = Settings.parse(src, dst, mirror.conf.hostname, href, settings.get("options", {}))
            npm_settings.check_destinations(
                (key, value["settings"]["dst"]) for key, value in data["packages"].items() if key != pkgid
            )
        except (KeyError, TypeError, ValueError, OSError, mirror.ConfigurationError) as exc:
            raise click.UsageError(f"Invalid npm maintenance configuration: {exc}") from exc
        if uid is None:
            uid = mirror.conf.uid
        if gid is None:
            gid = mirror.conf.gid
    elif config is not None:
        config_text = Path(config).read_text(encoding="utf-8")
        mirror.conf = mirror.structure.Config.load_from_dict(json.loads(config_text))
    else:
        mirror.conf = _build_minimal_config()

    mirror.conf.uid = uid if uid is not None else os.getuid()
    mirror.conf.gid = gid if gid is not None else os.getgid()

    # 2b. Resolve state dir for ftpsync temp tree BEFORE execute().
    mirror.STATE_PATH = _resolve_state_dir(state_dir)

    # 3. Build options and ad-hoc package.
    opts = _parse_options(option, options_json)
    if synctype == "npm":
        if opts.keys() != {"mode"} or opts["mode"] not in ("verify", "refresh"):
            raise click.UsageError("npm maintenance requires --option mode=verify or mode=refresh")
        opts = {**settings.get("options", {}), **opts}
    cfg = {
        "id": pkgid,
        "name": pkgid,
        "href": href if synctype == "npm" else "",
        "synctype": synctype,
        "syncrate": "",
        "link": [],
        "settings": {
            "hidden": True,
            "src": src or "",
            "dst": dst or "",
            "options": opts,
        },
    }
    mirror.packages = mirror.structure.Packages({pkgid: cfg})
    package = mirror.packages.get(pkgid)

    # 4. Run the sync.
    mirror.sync.set_standalone_mode(True)
    record = mirror.plugin.get_record(synctype)
    try:
        record.execute(package, mirror.log, "standalone")
    except Exception as exc:
        mirror.log.debug("Standalone plug-in %s failed", synctype, exc_info=True)
        _print_error(f"[ERROR] standalone {synctype} failed: {exc}")

    result = mirror.sync.get_standalone_result(pkgid)
    success, rc = result if result is not None else (False, None)

    # 5. Exit with appropriate code.
    sys.exit(0 if success else (rc if isinstance(rc, int) and rc else 1))
