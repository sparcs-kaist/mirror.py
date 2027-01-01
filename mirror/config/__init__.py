import copy
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import mirror
import mirror.config.config
import mirror.config.stat
import mirror.config.status
import mirror.event
import mirror.logger
import mirror.plugin
import mirror.structure
import mirror.toolbox

_reload_state_lock = threading.RLock()
# Block new RPC starts during removal polling without blocking completion callbacks.
_sync_request_lock = threading.RLock()

# --- Global Path Variables ---
CONFIG_PATH: Path
STAT_DATA_PATH: Path
STATUS_PATH: Path
SOCKET_PATH: str


# --- Private Helpers ---


def _atomic_write_json(path: Path, payload: dict, indent: int = 4, mode: int | None = None) -> None:
    """Write JSON atomically: tempfile in same dir, then os.replace.

    Args:
        path(Path): Final destination path.
        payload(dict): JSON-serializable content.
        indent(int): json.dumps indent.
        mode(int, optional): If set, chmod the file before the swap. tempfile.mkstemp
            produces 0o600 by default; pass 0o644 for files the web UI / monitoring
            must read. Plug-in status outputs are also written with 0o644 so
            consumers running as a different user (e.g. a web server) can read them.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=indent)
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _default_package_status() -> dict:
    return {
        "status": "UNKNOWN",
        "statusinfo": {"errorcount": 0},
    }


def _merge_package_config_with_stat(pkg_config: dict, existing_stat: dict | None) -> dict:
    """Merge config-owned package fields with known runtime-only stat fields."""
    merged = pkg_config.copy()
    if not existing_stat:
        merged["status"] = _default_package_status()
        return merged

    if "status" in existing_stat:
        merged["status"] = existing_stat["status"]
    else:
        merged["status"] = _default_package_status()

    if "lastsync" in existing_stat:
        merged["lastsync"] = existing_stat["lastsync"]
    else:
        legacy_status = existing_stat.get("status")
        if isinstance(legacy_status, dict):
            legacy_statusinfo = legacy_status.get("statusinfo", {})
            if "lastsync" in legacy_statusinfo:
                merged["lastsync"] = legacy_statusinfo["lastsync"]

    if "timestamp" in existing_stat:
        merged["timestamp"] = existing_stat["timestamp"]

    return merged


def _to_stat_package_dict(package_data: dict) -> dict:
    """Return only runtime package fields persisted to stat.json."""
    return {
        field: package_data[field]
        for field in ("status", "lastsync", "timestamp")
        if field in package_data
    }


# --- Loading Functions ---


def _unique_config_keys(pairs: list[tuple[str, object]]) -> dict:
    """Reject duplicate JSON keys before a later value can hide an earlier one."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate config key: {key!r}")
        result[key] = value
    return result


def _read_config(path: Path) -> dict:
    """Read a JSON configuration object without accepting duplicate keys."""
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_config_keys)
    if not isinstance(data, dict):
        raise mirror.ConfigurationError(
            f"Configuration file {path} must contain a JSON object"
        )
    return data


def load(conf_path: Path) -> None:
    """
    Loads the main config file, derives other paths from it, synchronizes
    with the persistent stat file, and loads the state into the application.
    """
    if not conf_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {conf_path}")

    try:
        config_dict = _read_config(conf_path)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Configuration file {conf_path} is not valid JSON: {exc}"
        ) from exc
    _load_from_dict(config_dict, source_path=conf_path, load_plugins=True)


def _validate_state_paths(config_path: Path | None, stat_path: Path, status_path: Path) -> None:
    """Reject aliases between configuration and runtime output files."""
    paths = [stat_path, status_path]
    if config_path is not None:
        paths.append(config_path)
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("Configuration, statfile and statusfile must use distinct paths.")


def _load_from_dict(config_dict: dict, *, source_path: Path | None = None, load_plugins: bool = True, is_reload: bool = False, deferred_removals: tuple[str, ...] = ()) -> None:
    """Load application state from an already-parsed config dictionary.

    Used by load() for initial startup and by the reload path when the config
    has already been read and parsed. The lock is held for the entire operation
    so that concurrent status reads see a consistent view.

    Args:
        config_dict(dict): Parsed JSON content of the configuration file.
        source_path(Path, optional): If provided, CONFIG_PATH is updated to
            this value. Pass None when calling from a reload that already has
            CONFIG_PATH set.
        load_plugins(bool): When True, call
            mirror.plugin.load_external_plugins() after loading the config.
            Set to False in contexts where plugin registration must be skipped
            (e.g. unit tests or partial reloads).
        is_reload(bool): Preserve live runtime state and refresh published outputs.
        deferred_removals(tuple): Keep these packages until their jobs finish.
    """
    global CONFIG_PATH, STAT_DATA_PATH, STATUS_PATH, SOCKET_PATH

    with _reload_state_lock:
        config_packages = config_dict.get("packages")
        if not isinstance(config_packages, dict):
            raise mirror.ConfigurationError(
                "Config file must contain a 'packages' object."
            )

        # 1. Derive paths from settings block
        config = config_dict.get("settings", {})
        stat_path_str = config.get("statfile")
        status_path_str = config.get("statusfile")

        if not stat_path_str or not status_path_str:
            raise ValueError("Config file must contain 'statfile' and 'statusfile' settings.")

        stat_path = Path(stat_path_str)
        status_path = Path(status_path_str)
        _validate_state_paths(source_path or globals().get("CONFIG_PATH"), stat_path, status_path)

        # Ensure STATE_PATH exists with restrictive permissions for ftpsync tempdirs.
        if not mirror.STATE_PATH.exists():
            mirror.STATE_PATH.mkdir(parents=True, mode=0o700, exist_ok=True)

        # 2. Load stat file and synchronize with config
        if stat_path.exists():
            raw = stat_path.read_text()
            try:
                stat_dict = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"Stat file {stat_path} is corrupt and cannot be parsed: {exc}. "
                    "Move it aside and restart to bootstrap a clean stat file."
                ) from exc
        else:
            stat_dict = {"packages": {}}
        stat_packages = stat_dict.get("packages", {})
        final_stat_packages = {}

        for pkg_id, pkg_config in config_packages.items():
            existing_stat = stat_packages.get(pkg_id)
            if is_reload and (current := mirror.packages.get(pkg_id)) is not None:
                # Completion can precede its asynchronous POST save.
                existing_stat = _to_stat_package_dict(current.to_dict())
            final_stat_packages[pkg_id] = _merge_package_config_with_stat(pkg_config, existing_stat)

        # Validate the complete candidate before replacing persistent state.
        full_stat_to_save = {
            "mirrorname": config_dict.get("mirrorname"),
            "packages": {
                pkg_id: _to_stat_package_dict(pkg_data)
                for pkg_id, pkg_data in final_stat_packages.items()
            },
        }
        candidate_conf = mirror.structure.Config.load_from_dict(config_dict)
        if load_plugins:
            mirror.logger.validate_logger_settings(candidate_conf.logger)
        previous_conf = getattr(mirror, "conf", None)
        previous_path = globals().get("CONFIG_PATH")
        try:
            if source_path is not None:
                CONFIG_PATH = source_path
            if load_plugins:
                # Plugin setup needs the candidate config before package validation.
                mirror.conf = candidate_conf
            plugins = mirror.plugin.startup_plugins(candidate_conf.plugins) if load_plugins else nullcontext()
            with plugins:
                candidate_packages = mirror.structure.Packages(final_stat_packages)
                _validate_sync_settings(candidate_packages, candidate_conf.hostname)
                for candidate in candidate_packages.values():
                    if not candidate.is_syncing():
                        continue
                    key = candidate.pkgid
                    current = mirror.packages.get(key) if is_reload else None
                    method = current.synctype if current else candidate.statusinfo.running_synctype
                    if isinstance(method, str) and method and method != candidate.synctype:
                        # After a master restart only the method survives, never credentials.
                        if current is None:
                            current = replace(candidate, synctype=method)
                        candidate_packages._defer_reload(current)
                if not is_reload:
                    for key in stat_packages.keys() - config_packages.keys():
                        saved = stat_packages[key]
                        status = saved.get("status") if isinstance(saved, dict) else None
                        if not isinstance(status, dict) or status.get("status") != "SYNC":
                            continue
                        info = status.get("statusinfo", {})
                        if not isinstance(info, dict) or not info.get("pending_removal"):
                            continue
                        if not isinstance(info.get("running_synctype"), str) or not info["running_synctype"]:
                            continue
                        # Restore only the identity and runtime state needed by completion.
                        pending = mirror.structure.Package(
                            pkgid=key, name=key, href="", link=[], disabled=True,
                            synctype=info["running_synctype"], syncrate=0, status="SYNC",
                            settings=mirror.structure.PackageSettings(hidden=True, src="", dst=""),
                            timestamp=saved.get("timestamp", 0), lastsync=saved.get("lastsync", 0),
                            statusinfo=mirror.structure.Package.StatusInfo.from_dict(info, info["running_synctype"]),
                        )
                        candidate_packages._defer_reload(pending)
                for key in deferred_removals:
                    current = mirror.packages.get(key)
                    if current and current.is_syncing():
                        candidate_packages._defer_reload(current)
                if candidate_packages._deferred or mirror.plugin._status_stat_hooks or mirror.plugin._stat_transform_owner:
                    full_stat_to_save = _build_stat_payload(candidate_conf.name, candidate_packages)
                _atomic_write_json(stat_path, full_stat_to_save, mode=0o600)
        except Exception:
            if previous_path is None:
                globals().pop("CONFIG_PATH", None)
            else:
                CONFIG_PATH = previous_path
            if previous_conf is None:
                vars(mirror).pop("conf", None)
            else:
                mirror.conf = previous_conf
            raise

        STAT_DATA_PATH = stat_path
        STATUS_PATH = status_path
        SOCKET_PATH = config.get("socket_path") or None
        mirror.conf = candidate_conf
        mirror.packages = candidate_packages
        if not is_reload:
            mirror.status = {}
        generate_and_save_web_status()
        _write_status_outputs()


def _serialize_current_plugin_settings() -> dict:
    """Serialize the live plugin settings back to the dict shape Config.load_from_dict expects.

    Returns:
        out(dict): Mapping of plugin name to {"enabled": bool}.
    """
    out: dict = {}
    for name, settings in (mirror.conf.plugins or {}).items():
        out[name] = {
            "enabled": getattr(settings, "enabled", True),
        }
    return out


def _validate_sync_settings(packages: mirror.structure.Packages, hostname: str) -> None:
    """Validate each sync method before publishing a configuration snapshot."""
    for package in packages.values():
        validate = mirror.sync.get_hooks(package.synctype).validate_settings
        if validate is not None:
            validate(package, packages, hostname)


def _validate_candidate_packages(sanitized_dict: dict) -> mirror.structure.Packages:
    """Build candidate Packages from sanitized config without mutating state.

    Replicates the stat-merge that _load_from_dict performs, but only
    in-memory. Raises if any Package.from_dict / Packages constructor fails.

    Args:
        sanitized_dict(dict): Sanitized config dict (post-override).
    """
    config_packages = sanitized_dict.get("packages", {})
    if STAT_DATA_PATH and STAT_DATA_PATH.exists():
        raw = STAT_DATA_PATH.read_text()
        try:
            current_stat = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Stat file {STAT_DATA_PATH} is corrupt: {exc}"
            ) from exc
        current_stat_packages = current_stat.get("packages", {})
    else:
        current_stat_packages = {}

    simulated: dict = {}
    for pkgid, pkg_config in config_packages.items():
        existing = current_stat_packages.get(pkgid)
        simulated[pkgid] = _merge_package_config_with_stat(pkg_config, existing)

    packages = mirror.structure.Packages(simulated)
    _validate_sync_settings(packages, sanitized_dict.get("hostname", ""))
    return packages


def _perform_reload() -> dict:
    """Keep RPC launches outside the entire reload, including the stop phase."""
    with _sync_request_lock:
        return _apply_reload()


def _apply_reload() -> dict:
    """Re-read config from disk and apply hot-reloadable changes.

    Sanitizes path-class / plugin / logger settings to current runtime values
    (warn-and-ignore policy), kills in-flight syncs of removed packages,
    validates the candidate config, then swaps state under
    ``_reload_state_lock``.

    Returns:
        result(dict): {
            "status": "ok" | "error",
            "added": [pkgid, ...],
            "removed": [pkgid, ...],
            "modified": [pkgid, ...],
            "killed_inflight": [pkgid, ...],
            "killed_timeout": [pkgid, ...],
            "warnings": [str, ...],
            "error": str (only when status=="error"),
        }
    """
    import mirror.socket.worker
    import mirror.structure
    import mirror.sync

    warnings: list[str] = []

    # Step a: Guard — CONFIG_PATH must be set and the file must exist.
    config_path: Path | None = globals().get("CONFIG_PATH")
    if not config_path or not Path(config_path).exists():
        return {"status": "error", "error": f"config path not set or does not exist: {config_path}"}

    # Step b: Read and parse the new config JSON.
    try:
        new_config_dict = _read_config(Path(config_path))
    except (OSError, TypeError, ValueError) as exc:
        return {"status": "error", "error": f"failed to read/parse config: {exc}"}

    # Step c: Validate top-level shape.
    if not isinstance(new_config_dict.get("settings"), dict):
        return {"status": "error", "error": "config missing required 'settings' dict"}
    if not isinstance(new_config_dict.get("packages"), dict):
        return {"status": "error", "error": "config missing required 'packages' dict"}

    # Step d: Build sanitized_dict — deep copy, then override runtime-locked fields.
    sanitized_dict = copy.deepcopy(new_config_dict)
    settings_block = sanitized_dict["settings"]

    def _check_and_override(key: str, current_value: str | int | None) -> None:
        supplied = settings_block.get(key)
        # Compare as strings so Path vs str differences don't matter.
        if supplied is not None and str(supplied) != str(current_value):
            warnings.append(f"{key} change requires daemon restart (kept current value)")
        settings_block[key] = current_value

    _check_and_override("socket_path", SOCKET_PATH)
    _check_and_override("logfolder", str(mirror.conf.logfolder))
    _check_and_override("webroot", str(mirror.conf.webroot))
    _check_and_override("statusfile", str(STATUS_PATH))
    _check_and_override("statfile", str(STAT_DATA_PATH))
    _check_and_override("uid", mirror.conf.uid)
    _check_and_override("gid", mirror.conf.gid)

    # logger: deep-copy current to avoid aliasing.
    supplied_logger = settings_block.get("logger")
    current_logger = copy.deepcopy(mirror.conf.logger)
    if supplied_logger is not None and supplied_logger != current_logger:
        warnings.append("logger change requires daemon restart (kept current value)")
    settings_block["logger"] = current_logger

    # plugins: serialize live state.
    current_plugins = _serialize_current_plugin_settings()
    supplied_plugins = settings_block.get("plugins")
    if supplied_plugins is not None and supplied_plugins != current_plugins:
        warnings.append("plugins change requires daemon restart (kept current value)")
    settings_block["plugins"] = current_plugins

    # socket: restart-only. The master socket is bound once at startup and is
    # never re-created on reload, so changing settings.socket here must not take
    # effect live. Lock it to the current value and warn if the user changed it.
    current_socket = mirror.conf.socket
    supplied_socket = settings_block.get("socket")
    if supplied_socket is not None:
        try:
            supplied_parsed = mirror.structure.Config.SocketSettings.from_dict(supplied_socket)
        except (AttributeError, TypeError, ValueError):
            supplied_parsed = None
        if supplied_parsed is None or (
            (supplied_parsed.uid, supplied_parsed.gid, supplied_parsed.mode)
            != (current_socket.uid, current_socket.gid, current_socket.mode)
        ):
            warnings.append("socket change requires daemon restart (kept current value)")
    settings_block["socket"] = current_socket.to_config_dict()

    # Step e: Validate candidate config — catch any error without touching state.
    try:
        _validate_state_paths(config_path, STAT_DATA_PATH, STATUS_PATH)
        mirror.structure.Config.load_from_dict(sanitized_dict)
    except (AttributeError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError) as exc:
        return {
            "status": "error",
            "error": f"config validation failed: {exc}",
            "warnings": warnings,
        }

    # Validate package ids without requiring full stat data.
    new_pkg_ids = set(sanitized_dict.get("packages", {}).keys())
    for pkgid in new_pkg_ids:
        try:
            mirror.structure.Packages._validate_id(pkgid)
        except ValueError as exc:
            return {
                "status": "error",
                "error": f"config validation failed: {exc}",
                "warnings": warnings,
            }

    # Validate full Package construction (synctype, required fields, etc.)
    # by simulating the stat-merge that _load_from_dict performs, but only
    # in-memory. This must happen BEFORE any state mutation.
    try:
        candidates = _validate_candidate_packages(sanitized_dict)
    except (AttributeError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError) as exc:
        return {
            "status": "error",
            "error": f"config validation failed: {exc}",
            "warnings": warnings,
            "added": [],
            "removed": [],
            "modified": [],
            "killed_inflight": [],
            "killed_timeout": [],
        }

    # Step f: Compute pkgid set diff.
    with _reload_state_lock:
        old_pkg_ids = set(mirror.packages.keys())

    added = list(new_pkg_ids - old_pkg_ids)
    removed = list(old_pkg_ids - new_pkg_ids)
    retained = new_pkg_ids & old_pkg_ids

    # Compare parsed fields so equivalent durations and omitted defaults match.
    fields = ("name", "synctype", "syncrate", "settings", "link", "href", "disabled")
    modified = []
    with _reload_state_lock:
        for pkgid in retained:
            old_pkg = mirror.packages.get(pkgid)
            candidate = candidates.get(pkgid)
            if any(getattr(candidate, field) != getattr(old_pkg, field) for field in fields):
                modified.append(pkgid)

    # Step g: Stop in-flight syncs for removed packages.
    killed_inflight: list[str] = []
    removed_with_inflight: set[str] = set()
    deferred_removals = []
    for pkgid in removed:
        with _reload_state_lock:
            pkg = mirror.packages.get(pkgid)
            if pkg is None or not pkg.is_syncing():
                continue
            if mirror.sync.is_preparing(pkgid) or pkgid in mirror.packages._deferred:
                deferred_removals.append(pkgid)
                continue
        if pkg.is_syncing():
            removed_with_inflight.add(pkgid)
            try:
                result = mirror.socket.worker.stop_command(job_id=pkgid)
                status = result.get("status") if isinstance(result, dict) else None
                if status == "stopped":
                    killed_inflight.append(pkgid)
                else:
                    warnings.append(f"package {pkgid}: worker did not confirm stop (status={status!r})")
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                warnings.append(f"package {pkgid}: stop request failed: {exc}")
                mirror.log.error(f"_perform_reload: stop_command({pkgid}) failed: {exc}")

    # Step h: Active-poll wait — up to 10 seconds, every 100ms.
    killed_timeout: list[str] = []
    if removed_with_inflight:
        deadline = time.monotonic() + 10.0
        remaining = set(removed_with_inflight)
        while remaining and time.monotonic() < deadline:
            for pkgid in list(remaining):
                if not (pkg := mirror.packages.get(pkgid)) or not pkg.is_syncing():
                    remaining.discard(pkgid)
                    continue
                try:
                    mirror.socket.worker.get_progress(pkgid)
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    mirror.log.debug(
                        "_perform_reload: get_progress(%s) failed while waiting: %s",
                        pkgid,
                        exc,
                    )
            if remaining:
                time.sleep(0.1)
        killed_timeout = list(remaining)

    # Recheck active jobs under the same lock as the state swap.
    with _reload_state_lock:
        _load_from_dict(
            sanitized_dict, load_plugins=False, is_reload=True,
            deferred_removals=tuple(deferred_removals),
        )
        for pkgid, replacement in mirror.packages._deferred.items():
            change = "removal" if replacement is None else "synctype change"
            warnings.append(f"package {pkgid}: {change} deferred until sync completes")

    return {
        "status": "ok",
        "added": added,
        "removed": removed,
        "modified": modified,
        "killed_inflight": killed_inflight,
        "killed_timeout": killed_timeout,
        "warnings": warnings,
    }


def reload() -> dict:
    """Reloads all configurations.

    This is now a thin wrapper around ``_perform_reload``; see that function
    for the orchestration details.
    """
    return _perform_reload()


def _validate_status_result(result: object) -> dict:
    """Require a JSON object before a plug-in result enters the shared payload."""
    if not isinstance(result, dict):
        raise TypeError("Status plug-in must return a dictionary")
    json.dumps(result, allow_nan=False)
    return result


def _collect_status_fields(package: mirror.structure.Package, hooks: list[tuple[str, Callable]], field: str) -> dict:
    """Isolate optional plug-in fields so one broken hook cannot prevent a state write."""
    extras = {}
    for plugin_name, hook in hooks:
        try:
            contributed = hook(package)
            if contributed:
                extras[plugin_name] = _validate_status_result(contributed)
        except Exception as exc:
            mirror.log.warning(f"Status plug-in {plugin_name} {field} failed: {exc}", exc_info=mirror.debug)
    return extras


def _apply_status_transform(payload: dict, owner: tuple[str, Callable] | None, channel: str) -> dict:
    """Keep the original payload if a transform mutates its input and then fails."""
    if owner is None:
        return payload
    plugin_name, transform = owner
    try:
        return _validate_status_result(transform(copy.deepcopy(payload)))
    except Exception as exc:
        mirror.log.warning(f"{channel} transform from plug-in '{plugin_name}' failed: {exc}", exc_info=mirror.debug)
        return payload


def generate_and_save_web_status() -> None:
    """
    Generates the web status dictionary from the current package states
    and saves it to the status.json file.
    """
    if not STATUS_PATH:
        mirror.log.error("Cannot save web status, path not set.")
        return

    with _reload_state_lock:
        web_status = {
            "mirrorname": mirror.conf.name,
            "lastupdate": time.time() * 1000,
            "lists": [],
        }

        package_ids = mirror.packages.keys()
        for pkg_id in package_ids:
            package = getattr(mirror.packages, pkg_id)
            if package.settings.hidden:
                continue
            web_status["lists"].append(pkg_id)

            web_status[pkg_id] = {
                "name": package.name,
                "id": package.pkgid,
                "status": package.status,
                "synctype": package.synctype,
                "syncrate": mirror.toolbox.format_iso_duration(package.syncrate),
                "syncurl": package.settings.src,
                "href": package.href,
                "lastsync": package.lastsync,
                "lastsuccesstime": package.statusinfo.lastsuccesstime,
                "lasterrortime": package.statusinfo.lasterrortime,
                "lastsuccesslog": package.statusinfo.lastsuccesslog,
                "lasterrorlog": package.statusinfo.lasterrorlog,
                "errorcount": package.statusinfo.errorcount,
                "links": [link.to_dict() for link in package.link],
            }
            extras = _collect_status_fields(package, mirror.plugin._status_web_hooks, "extend_web_status_fields")
            if extras:
                web_status[pkg_id]["plugins"] = extras

        web_status = _apply_status_transform(web_status, mirror.plugin._web_status_transform_owner, "Web status")

        try:
            _atomic_write_json(STATUS_PATH, web_status, mode=0o644)
            mirror.status = web_status
            mirror.log.info(f"Web status successfully generated and saved to {STATUS_PATH}")
        except (AttributeError, OSError, TypeError, ValueError) as e:
            mirror.log.error(f"Failed to save web status to {STATUS_PATH}: {e}")


def _build_stat_payload(name: str, packages: mirror.structure.Packages) -> dict:
    """Apply active status extensions to the supplied package snapshot."""
    packages_dict = {}
    package_ids = packages.keys()
    for pkg_id in package_ids:
        package = packages.get(pkg_id)
        pkg_dict = package.to_dict()
        if isinstance(packages, mirror.structure.Packages) and packages._deferred.get(pkg_id, package) is None:
            pkg_dict["status"]["statusinfo"]["pending_removal"] = True
        extras = _collect_status_fields(package, mirror.plugin._status_stat_hooks, "extend_stat_fields")
        if extras:
            pkg_dict["status"]["statusinfo"]["plugins"] = extras
        packages_dict[pkg_id] = _to_stat_package_dict(pkg_dict)

    full_stat = {
        "mirrorname": name,
        "packages": packages_dict,
    }

    result = _apply_status_transform(full_stat, mirror.plugin._stat_transform_owner, "Stat")
    if result is not full_stat:
        for pkg_id in packages_dict:
            package = packages.get(pkg_id)
            method = package.synctype
            private = package.statusinfo.sync_state
            if not private or method not in private:
                continue
            try:
                persisted = result["packages"][pkg_id]["status"]["statusinfo"][method]
            except (KeyError, TypeError):
                persisted = None
            if persisted != private[method]:
                mirror.log.warning(f"Ignoring stat transform that changed private {method} state for {pkg_id}")
                return full_stat
    return result


def save_stat_data() -> bool:
    """Save the current package states.

    Returns:
        True only after the atomic replacement succeeded.
    """
    if not STAT_DATA_PATH:
        mirror.log.error("Cannot save stat data, path not set.")
        return False

    with _reload_state_lock:
        full_stat = _build_stat_payload(mirror.conf.name, mirror.packages)
        try:
            _atomic_write_json(STAT_DATA_PATH, full_stat, mode=0o600)
        except (OSError, TypeError, ValueError) as e:
            mirror.log.error(f"Failed to save stat data to {STAT_DATA_PATH}: {e}")
            return False
        return True


def _resolve_output_path(plugin_name: str, output: mirror.plugin.StatusOutput) -> Path:
    """Resolve the path for a StatusOutput, honoring config-based override.

    Args:
        plugin_name(str): Owning plug-in name.
        output(mirror.plugin.StatusOutput): Output declaration.

    Returns:
        path(Path): Resolved filesystem path.
    """
    import mirror.plugin as _plugin

    if output.config_path_key:
        try:
            cfg = _plugin.get_config(plugin_name)
            override = cfg.get(output.config_path_key)
            if override:
                return Path(override)
        except KeyError:
            pass
    return Path(output.default_path)


def _write_status_outputs() -> None:
    """Write each plug-in-declared status output file.

    Outputs are written world-readable (0o644), matching mirror.py's own
    status.json, so consumers running as a different user (e.g. a web server)
    can read them.

    Per-plug-in isolation: failures are logged via mirror.log.warning and
    other outputs proceed.
    """
    import mirror.plugin as _plugin

    claimed = {
        Path(path).resolve()
        for key in ("CONFIG_PATH", "STAT_DATA_PATH", "STATUS_PATH")
        if (path := globals().get(key)) is not None
    }
    for output_name, (plugin_name, output) in _plugin._status_outputs.items():
        try:
            path = _resolve_output_path(plugin_name, output)
            target = path.resolve()
            if target in claimed:
                raise ValueError(f"output path already in use: {path}")
            claimed.add(target)
            payload = output.build(list(mirror.packages.values()))
            _atomic_write_json(path, payload, mode=0o644)
        except Exception as e:
            mirror.log.warning(
                f"Status output '{output_name}' from plug-in '{plugin_name}' failed: {e}",
                exc_info=mirror.debug,
            )


@mirror.event.listener("MASTER.PACKAGE_STATUS_UPDATE.POST")
def _on_package_status_update(*args: object, **kwargs: object) -> None:
    """Automatically save status and stats when a package status changes."""
    generate_and_save_web_status()
    save_stat_data()
    _write_status_outputs()
