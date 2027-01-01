import json
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import mirror
import mirror.event
import mirror.toolbox


@dataclass
class Options:
    def get(self, key: str, default: Any = None) -> Any:
        """Return attribute value by name, or default if not present."""
        return getattr(self, key, default)

    def to_dict(self) -> dict:
        """Serialize dataclass fields to a dictionary."""
        return asdict(self)

    def to_json(self) -> str:
        """Serialize dataclass fields to a JSON string."""
        return json.dumps(self.to_dict())


@dataclass
class PackageSettings(Options):
    hidden: bool
    src: str
    dst: str
    options: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> "PackageSettings":
        """Build PackageSettings from a config dict, ignoring unknown keys.

        Args:
            data(dict): Raw package settings dictionary.

        Returns:
            settings(PackageSettings): Populated instance.
        """
        known_fields = {"hidden", "src", "dst", "options"}
        filtered_data = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered_data)


@dataclass
class Package:
    @dataclass
    class Link(Options):
        rel: str
        href: str

    @dataclass
    class StatusInfo(Options):
        lasterrorlog: str | None = None
        lastsuccesslog: str | None = None
        runninglog: str | None = None
        errorcount: int = 0
        lastsuccesstime: float = 0.0
        lasterrortime: float = 0.0
        running_synctype: str | None = None
        sync_state: dict[str, dict] = field(default_factory=dict)

        @classmethod
        def from_dict(cls, data: dict, method: str | None = None) -> "Package.StatusInfo":
            """Restore private state only for the job's registered checkpoint handler."""
            known_fields = {
                "lasterrorlog",
                "lastsuccesslog",
                "runninglog",
                "running_synctype",
                "errorcount",
                "lastsuccesstime",
                "lasterrortime",
            }
            filtered_data = {k: v for k, v in data.items() if k in known_fields}
            info = cls(**filtered_data)
            if (isinstance(method, str) and method not in known_fields
                    and method not in {"plugins", "pending_removal", "lastsync", "sync_state"}
                    and isinstance(data.get(method), dict)
                    and mirror.sync.get_hooks(method).checkpoint is not None):
                info.sync_state[method] = data[method]
            return info

    pkgid: str
    name: str
    status: str
    href: str
    synctype: str
    syncrate: int
    link: list[Link]
    settings: PackageSettings
    lastsync: float = 0.0
    disabled: bool = False
    timestamp: float = 0.0
    statusinfo: StatusInfo = field(default_factory=StatusInfo)

    @staticmethod
    def from_dict(config: dict) -> "Package":
        import mirror.sync
        from mirror.toolbox import parse_iso_duration

        # Validation
        synctype = config["synctype"]
        if synctype not in mirror.sync.methods:
            raise ValueError(f"Sync type not in {mirror.sync.methods}")

        # Handle status and statusinfo from stat object
        status_obj = config.get("status", "UNKNOWN")
        if isinstance(status_obj, dict):
            status = status_obj.get("status", "UNKNOWN")
            statusinfo_dict = status_obj.get("statusinfo", {})
        else:
            status = status_obj
            statusinfo_dict = config.get("statusinfo", {})

        # Prefer the current top-level stat field, with legacy statusinfo fallback.
        lastsync = config.get("lastsync", statusinfo_dict.get("lastsync", 0.0))

        method = statusinfo_dict.get("running_synctype") if status == "SYNC" else None
        return Package(
            pkgid=config["id"],
            name=config["name"],
            status=status,
            href=config["href"],
            synctype=synctype,
            syncrate=parse_iso_duration(config["syncrate"]),
            link=[Package.Link(lnk['rel'], lnk['href']) for lnk in config["link"]],
            settings=PackageSettings.from_dict(config["settings"]),
            lastsync=lastsync,
            disabled=bool(config.get("disabled", False)),
            timestamp=config.get("timestamp", 0.0),
            statusinfo=Package.StatusInfo.from_dict(statusinfo_dict, method or synctype),
        )

    def __str__(self) -> str:
        return self.pkgid

    def set_status(self, status: Literal["ACTIVE", "SYNC", "ERROR", "UNKNOWN"], logfile: Path | None = None, *, new_attempt: bool = False) -> None:
        if status == self.status and not (status == "ERROR" and new_attempt):
            return
        status_list = ('ACTIVE', 'SYNC', 'ERROR', 'UNKNOWN')
        if status not in status_list:
            mirror.log.error(f"Invalid status: {status}")
            if mirror.debug:
                raise ValueError(f"Invalid status: {status}")
            return

        mirror.event.post_event(
            "MASTER.PACKAGE_STATUS_UPDATE.PRE",
            self,
            status,
            wait=True,
        )
        self.timestamp = time.time() * 1000
        self.status = status

        now = time.time()
        if status == "ACTIVE":
            self.statusinfo.lastsuccesstime = now
            self.statusinfo.errorcount = 0
            self.statusinfo.lasterrortime = 0.0
            self.statusinfo.lasterrorlog = None
            if logfile:
                self.statusinfo.lastsuccesslog = str(logfile)
        elif status == "ERROR":
            self.statusinfo.errorcount += 1
            self.statusinfo.lasterrortime = now
            if logfile:
                self.statusinfo.lasterrorlog = str(logfile)

        self.statusinfo.running_synctype = self.synctype if status == "SYNC" else None
        if status != "SYNC":
            packages = getattr(mirror, "packages", None)
            if isinstance(packages, Packages) and self.pkgid in packages._deferred:
                packages._finish_deferred(self)

        mirror.event.post_event(
            "MASTER.PACKAGE_STATUS_UPDATE.POST",
            self,
            status,
        )

    def to_dict(self) -> dict:
        """Serialize the package to a stat-format dictionary.

        Returns:
            data(dict): Package fields with "id" key and ISO 8601 syncrate.
        """
        package_dict = asdict(self)
        # Convert pkgid -> id
        package_dict["id"] = package_dict.pop("pkgid")
        package_dict["syncrate"] = mirror.toolbox.format_iso_duration(self.syncrate)
        package_dict["link"] = [link.to_dict() for link in self.link]
        package_dict["settings"] = self.settings.to_dict()

        # stat format: status is an object containing status and statusinfo
        package_dict["status"] = {
            "status": self.status,
            "statusinfo": self.statusinfo.to_dict(),
        }
        info = package_dict["status"]["statusinfo"]
        private = info.pop("sync_state")
        if self.synctype in private:
            info[self.synctype] = private[self.synctype]
        if self.is_syncing():
            info["running_synctype"] = self.synctype
        else:
            info.pop("running_synctype", None)
        if "statusinfo" in package_dict:
            del package_dict["statusinfo"]

        return package_dict

    def to_status_dict(self) -> dict:
        """Serialize fields safe for status RPC responses.

        Returns:
            data(dict): Display and runtime status fields without package settings.
        """
        info = self.statusinfo.to_dict()
        info.pop("sync_state")
        return {
            "id": self.pkgid,
            "name": self.name,
            "href": self.href,
            "synctype": self.synctype,
            "syncrate": mirror.toolbox.format_iso_duration(self.syncrate),
            "link": [link.to_dict() for link in self.link],
            "disabled": self.disabled,
            "lastsync": self.lastsync,
            "timestamp": self.timestamp,
            "status": {
                "status": self.status,
                "statusinfo": info,
            },
        }

    def to_json(self) -> str:
        """Serialize the package to a JSON string."""
        return json.dumps(self.to_dict())

    def is_syncing(self) -> bool:
        """Return True if the package status is SYNC."""
        return self.status == "SYNC"

    def is_disabled(self) -> bool:
        """Return True if the package is disabled."""
        return self.disabled

    def _path_check(self, path: Path) -> None:
        if mirror.debug:
            return
        if not path.exists():
            raise FileNotFoundError(f"{path} does not exist")


class Packages(Options):
    def __init__(self, pkgs: dict) -> None:
        """Build the package collection from a config dict.

        Args:
            pkgs(dict): Mapping of pkgid -> package config dict.

        Raises:
            ValueError: If a pkgid collides with a Packages attribute or method name.
        """
        for pkgid, data in pkgs.items():
            self._validate_id(pkgid)
            if data["id"] != pkgid:
                raise ValueError(f"Package id must match its map key '{pkgid}'")
        self._deferred: dict[str, Package | None] = {}
        self._keys = list(pkgs.keys())
        for key, data in pkgs.items():
            setattr(self, key, Package.from_dict(data))

    def _defer_reload(self, running: Package) -> None:
        """Keep the running job in the candidate collection until completion."""
        key = running.pkgid
        replacement = self.get(key)
        if replacement is None:
            self._validate_id(key)
            self._keys.append(key)
        self._deferred[key] = replacement
        setattr(self, key, running)

    def _finish_deferred(self, package: Package) -> None:
        """Publish a deferred reload under the state lock, preserving readers' snapshots."""
        from copy import copy

        key = package.pkgid
        if self.get(key) is not package:
            return
        updated = copy(self)
        updated._deferred = self._deferred.copy()
        replacement = updated._deferred.pop(key)
        if replacement is None:
            updated._keys = [pkgid for pkgid in self._keys if pkgid != key]
            delattr(updated, key)
        else:
            replacement.status = package.status
            replacement.statusinfo = package.statusinfo
            replacement.lastsync = package.lastsync
            replacement.timestamp = package.timestamp
            setattr(updated, key, replacement)
        mirror.packages = updated

    @classmethod
    def _validate_id(cls, pkgid: str) -> None:
        """Reject pkgids that collide with reserved attributes or start with '_'.

        Args:
            pkgid(str): Candidate package identifier.

        Raises:
            ValueError: If the pkgid collides with a reserved attribute name.
        """
        if not pkgid.strip():
            raise ValueError("Invalid package id: expected a non-empty string")
        if pkgid in cls._reserved_attrs() or pkgid.startswith("_"):
            raise ValueError(
                f"Invalid package id '{pkgid}': collides with a reserved attribute"
            )

    @staticmethod
    def _reserved_attrs() -> set[str]:
        """Return attribute and method names a pkgid must not collide with."""
        return {
            "get", "items", "keys", "values", "to_dict",
            "lists", "mirrorname", "lastupdate",
            "_keys", "_reserved_attrs", "_validate_id",
        }

    def __repr__(self) -> str:
        return f"Packages(ids={self._keys})"

    def get(self, key: str) -> Package | None:
        if key in self._keys:
            return getattr(self, key)
        return None

    def __getitem__(self, key: str) -> Package:
        if key in self._keys:
            return getattr(self, key)
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def items(self) -> dict[str, Package]:
        return {key: getattr(self, key) for key in self._keys}

    def keys(self) -> list[str]:
        return list(self._keys)

    def values(self) -> list["Package"]:
        return [getattr(self, key) for key in self._keys]

    def to_dict(self) -> dict:
        return {key: getattr(self, key).to_dict() for key in self._keys}


@dataclass
class PluginSettings(Options):
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict) -> "PluginSettings":
        """Build PluginSettings from a config dict, ignoring unknown keys.

        Args:
            data(dict): Raw plugin settings dictionary.

        Returns:
            settings(PluginSettings): Populated instance.
        """
        known = {"enabled"}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


@dataclass
class Config:
    @dataclass
    class FTPSync(Options):
        maintainer: str = ""
        sponsor: str = ""
        country: str = ""
        location: str = ""
        throughput: str = ""
        include: str = ""
        exclude: str = ""

    @dataclass
    class SocketSettings(Options):
        uid: int | None = None
        gid: int | None = None
        mode: int = 0o600

        @classmethod
        def from_dict(cls, data: dict) -> "Config.SocketSettings":
            """Build SocketSettings from the settings.socket config dict.

            Args:
                data(dict): Raw socket settings ({"uid", "gid", "mode"}).

            Returns:
                settings(SocketSettings): Parsed instance. uid/gid stay None
                    when absent (no chown). mode defaults to 0o600 and is parsed
                    from an octal string (e.g. "0770") via parse_file_mode.
            """
            from mirror.toolbox import parse_file_mode

            def _opt_id(name: str, raw: object) -> int | None:
                if raw is None:
                    return None
                # bool is a subclass of int; reject it explicitly.
                if isinstance(raw, bool) or not isinstance(raw, int):
                    raise mirror.ConfigurationError(
                        f"settings.socket.{name} must be an integer or omitted"
                    )
                return raw

            uid = _opt_id("uid", data.get("uid"))
            gid = _opt_id("gid", data.get("gid"))
            mode_raw = data.get("mode")
            mode = parse_file_mode(mode_raw) if mode_raw is not None else 0o600
            return cls(uid=uid, gid=gid, mode=mode)

        def to_config_dict(self) -> dict:
            """Serialize back to the settings.socket config shape.

            mode is emitted as an octal string; uid/gid are omitted when None
            so the result round-trips through from_dict.

            Returns:
                data(dict): {"mode": <octal string>} plus uid/gid when set.
            """
            out: dict = {"mode": format(self.mode, "04o")}
            if self.uid is not None:
                out["uid"] = self.uid
            if self.gid is not None:
                out["gid"] = self.gid
            return out

    name: str
    hostname: str
    lastsettingmodified: int
    errorcontinuetime: int

    logfolder: Path
    webroot: Path
    statusfile: Path
    ftpsync: FTPSync

    uid: int
    gid: int

    maintainer: dict

    localtimezone: str
    logger: dict
    max_runtime_seconds: int = 0
    plugins: dict[str, PluginSettings] = field(default_factory=dict)
    socket: "Config.SocketSettings" = field(default_factory=lambda: Config.SocketSettings())

    @staticmethod
    def _parse_plugins(raw: object) -> "dict[str, PluginSettings]":
        """Parse the raw plugins config value into a dict of PluginSettings.

        Handles three shapes:
        - dict: coerce each value through PluginSettings.from_dict.
        - list: log a deprecation warning and return an empty dict.
        - missing/None: return an empty dict.

        Args:
            raw(object): The raw value read from config["settings"]["plugins"].

        Returns:
            plugins(dict[str, PluginSettings]): Parsed plugin settings map.
        """
        if raw is None:
            return {}
        if isinstance(raw, list):
            mirror.log.warning(
                "Legacy 'plugins' list-of-strings shape detected; the entry-points-based"
                " plug-in system supersedes file-path entries. Migrate config to dict shape."
            )
            return {}
        if isinstance(raw, dict):
            return {name: PluginSettings.from_dict(value) for name, value in raw.items()}
        mirror.log.warning(
            f"Unexpected 'plugins' value type {type(raw).__name__!r}; ignoring."
        )
        return {}

    @staticmethod
    def load_from_dict(config: dict) -> "Config":
        """Build a Config instance from the parsed JSON config dict.

        Args:
            config(dict): Top-level config dictionary.

        Returns:
            conf(Config): Populated Config instance.
        """
        from mirror.toolbox import parse_iso_duration

        raw_plugins = config["settings"].get("plugins")
        max_runtime_seconds = parse_iso_duration(config["settings"].get("max_runtime", ""))
        # 6 hours; many real syncs (initial Debian, large rsync) legitimately
        # run several hours, so a sub-6h cap is almost always a misconfiguration.
        if 0 < max_runtime_seconds < 21600:
            mirror.log.warning(
                f"settings.max_runtime={max_runtime_seconds}s is below 6h; "
                "12h or more is recommended to avoid killing legitimate long-running syncs"
            )
        uid = config["settings"].get("uid", 0)
        gid = config["settings"].get("gid", 0)
        if uid == 0 or gid == 0:
            root_fields = ", ".join(
                field for field, value in (("settings.uid", uid), ("settings.gid", gid))
                if value == 0
            )
            mirror.log.warning(
                f"{root_fields} use root; configure non-root IDs "
                "to run sync jobs and own logs with reduced privileges"
            )

        return Config(
            name=config.get("mirrorname", ""),
            hostname=config.get("hostname", ""),
            lastsettingmodified=config.get("lastsettingmodified", 0),
            errorcontinuetime=config["settings"].get("errorcontinuetime", 60),
            logfolder=Path(config["settings"]["logfolder"]),
            webroot=Path(config["settings"]["webroot"]),
            statusfile=Path(config["settings"]["statusfile"]),
            uid=uid,
            gid=gid,
            ftpsync=Config.FTPSync(**config["settings"].get("ftpsync", {})),
            maintainer=config["settings"].get("maintainer", {}),
            localtimezone=config["settings"]["localtimezone"],
            logger=config["settings"]["logger"],
            max_runtime_seconds=max_runtime_seconds,
            plugins=Config._parse_plugins(raw_plugins),
            socket=Config.SocketSettings.from_dict(config["settings"].get("socket", {})),
        )

    def _path_check(self, path: Path) -> None:
        if mirror.debug:
            return
        if not path.exists():
            raise FileNotFoundError(f"{path} does not exist")
        if not path.is_dir():
            raise NotADirectoryError(f"{path} is not a directory")

    def to_dict(self) -> dict:
        """Serialize Config to a dictionary matching the config.json schema.

        Returns:
            data(dict): Config as a serializable dict.
        """
        from mirror.toolbox import format_iso_duration

        return {
            "mirrorname": self.name,
            "hostname": self.hostname,
            "settings": {
                "logfolder": str(self.logfolder),
                "webroot": str(self.webroot),
                "statusfile": str(self.statusfile),
                "localtimezone": self.localtimezone,
                "errorcontinuetime": self.errorcontinuetime,
                "max_runtime": format_iso_duration(self.max_runtime_seconds),
                "maintainer": self.maintainer,
                "gid": self.gid,
                "uid": self.uid,
                "ftpsync": self.ftpsync.to_dict(),
                "logger": self.logger,
                "plugins": {name: ps.to_dict() for name, ps in self.plugins.items()},
                "socket": self.socket.to_config_dict(),
            },
        }

    def to_json(self) -> str:
        """Serialize Config to a JSON string."""
        return json.dumps(self.to_dict())
