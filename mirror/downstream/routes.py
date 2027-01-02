"""Load host subscriptions and build SSH argument vectors."""

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import mirror.config


@dataclass(frozen=True)
class Route:
    host: str
    user: str
    identity_file: str
    port: int
    protocol: str
    method: str

    @property
    def identity(self) -> str:
        """Distinguish host reuse without persisting SSH configuration."""
        return hashlib.sha256(repr(self).encode()).hexdigest()

    def command(self, package: str, op: str, **fields: object) -> list[str]:
        """Construct a single forced command with no remote shell interpolation."""
        _identifier(package)
        if self.protocol == "standard":
            if op != "push":
                raise ValueError("Standard peers only accept push")
            remote = f"sync:archive:{package} sync:all"
        else:
            payload = json.dumps(dict(fields, op=op, package=package), separators=(",", ":"))
            remote = "mirrorpy " + base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
        return [
            "ssh", "-T", "-F", "/dev/null", "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3", "-p", str(self.port),
            "-i", self.identity_file, "--", f"{self.user}@{self.host}", remote,
        ]


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,254}", value):
        raise ValueError("Invalid downstream identifier")


def load_routes(config: Path, packages: set[str]) -> dict[str, dict[str, Route]]:
    """Validate the complete file before exposing any routes to the scheduler."""
    try:
        data = mirror.config._read_config(config.with_name("downstreams.json"))
    except FileNotFoundError:
        return {}
    routes: dict[str, dict[str, Route]] = {}
    for host, spec in data.items():
        _identifier(host)
        if not isinstance(spec, dict) or not isinstance(spec.get("packages"), dict):
            raise ValueError(f"Missing package map for {host}")
        user = spec.get("user")
        _identifier(user)
        key = spec.get("identity_file")
        if not isinstance(key, str) or not Path(key).is_absolute() or any(c in key for c in "\0\r\n%$"):
            raise ValueError(f"Invalid identity file for {host}")
        port = spec.get("port", 22)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"Invalid SSH port for {host}")
        protocol = spec.get("protocol", "standard")
        if protocol not in ("standard", "mirrorpy"):
            raise ValueError(f"Invalid protocol for {host}")
        for package, options in spec["packages"].items():
            _identifier(package)
            if not isinstance(options, dict):
                raise ValueError(f"Invalid subscription for {host}")
            if set(options) - {"method"}:
                raise ValueError(f"Unknown subscription setting for {host}")
            if protocol == "mirrorpy" and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", package):
                raise ValueError("Invalid Mirror.py package identifier")
            method = options.get("method", "push")
            if method not in ("push", "zfs", "zfs-ftpsync") or (protocol == "standard" and method != "push"):
                raise ValueError(f"Unsupported delivery method for {host}")
            if package not in packages:
                mirror.log.warning("Ignoring unknown downstream package %s", package)
                continue
            routes.setdefault(package, {})[host] = Route(host, user, key, port, protocol, method)
    return routes
