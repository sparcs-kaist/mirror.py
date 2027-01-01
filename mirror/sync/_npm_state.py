from mirror.structure import Package
from mirror.toolbox import parse_iso_duration

from ._npm_registry import REGISTRY, package_name

import hashlib
import os
import re
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_RETRIES = 1024
MAX_DELETIONS = 1000
_HOST_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_WEB_COMPONENT = re.compile(r"[a-zA-Z0-9._~-]+")


@dataclass(frozen=True)
class Settings:
    """Validated non-secret inputs shared by the master and worker."""

    dst: Path
    base: str
    concurrency: int
    scan_interval: int

    @classmethod
    def parse(cls, src: str, dst: str, hostname: str, href: str, options: dict) -> "Settings":
        """Validate registry settings without reading the filesystem.

        Args:
            src: Official source registry.
            dst: Dedicated local destination.
            hostname: Configured public DNS name.
            href: Absolute web path.
            options: Per-package npm options.

        Returns:
            Normalized settings for command construction and execution.
        """
        if src not in (REGISTRY, REGISTRY + "/"):
            raise ValueError("npm src must be https://registry.npmjs.org")
        if (not isinstance(dst, str) or not dst.startswith("/") or dst.startswith("//")
                or dst == "/" or str(Path(dst)) != dst or ".." in Path(dst).parts
                or any(not _WEB_COMPONENT.fullmatch(part) for part in Path(dst).parts[1:])):
            raise ValueError("npm dst must be a normalized non-root absolute path")
        if not isinstance(hostname, str) or len(hostname) > 253 or not all(_HOST_LABEL.fullmatch(part) for part in hostname.split(".")):
            raise ValueError("npm requires a valid hostname")
        if not isinstance(href, str) or not href.startswith("/") or "//" in href:
            raise ValueError("npm href must be an absolute web path")
        parts = href.strip("/").split("/") if href != "/" else []
        if any(not _WEB_COMPONENT.fullmatch(part) or part in (".", "..") for part in parts):
            raise ValueError("Invalid npm href component")
        if not isinstance(options, dict) or options.keys() - {"concurrency", "scan_interval"}:
            raise ValueError("Unknown npm options")
        concurrency = options.get("concurrency", 16)
        if type(concurrency) is not int or not 1 <= concurrency <= 64:
            raise ValueError("npm concurrency must be an integer from 1 to 64")
        interval = options.get("scan_interval", "P7D")
        if not isinstance(interval, str) or not 0 < (seconds := parse_iso_duration(interval)) <= 2**63 - 1:
            raise ValueError("npm scan_interval must be a positive duration")
        return cls(Path(dst), f"https://{hostname.lower()}{href.rstrip('/')}/", concurrency, seconds)

    @classmethod
    def from_package(cls, package: Package, hostname: str) -> "Settings":
        """Resolve options for an npm package.

        Args:
            package: Mirror package from configuration.
            hostname: Public mirror host.

        Returns:
            Validated npm settings.
        """
        settings = package.settings
        return cls.parse(settings.src, settings.dst, hostname, package.href, settings.options)

    def check_destinations(self, others: Iterable[tuple[str, str]]) -> None:
        """Reject overlapping public or private trees before opening any files.

        Args:
            others: IDs and destinations of the other configured packages.

        Returns:
            None when both npm directories are dedicated to this package.
        """
        private = self.dst.with_name(f".{self.dst.name}-private")
        for pkgid, destination in others:
            if not isinstance(destination, str) or not destination.startswith("/"):
                continue
            other = Path(os.path.normpath("/" + destination.lstrip("/")))
            for root in (self.dst, private):
                if root.is_relative_to(other) or other.is_relative_to(root):
                    raise ValueError(f"npm destination overlaps package {pkgid!r}")

    @property
    def identity(self) -> str:
        """Return a stable fingerprint binding cursors to a source and destination."""
        return hashlib.sha256(f"{REGISTRY}\0{self.dst}".encode()).hexdigest()

    @property
    def publication(self) -> str:
        """Return the fingerprint used to detect changes to public URLs."""
        return hashlib.sha256(self.base.encode()).hexdigest()


@dataclass
class Progress:
    """Bounded state for one configured npm mirror, independent of archive count."""

    identity: str
    publication: str
    run_id: str
    batch: int = 0
    retry_at: int = 0
    blocked_deletions: int = 0
    phase: str = "initial"
    initial_seq: int | None = None
    revisit_seq: int | None = None
    last_key: str = ""
    last_seq: int = 0
    target: int = 0
    copied: int = 0
    scan_phase: str = "catalog"
    scan_cursor: str = ""
    root_offset: int = 0
    scope_offset: int = 0
    scan_count: int = 0
    scan_started: int = 0
    scan_completed: int = 0
    scan_target: int = 0
    retry: dict[str, dict] = field(default_factory=dict)
    pending: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(cls, data: dict) -> "Progress":
        """Validate the complete checkpoint at both ends of the worker channel.

        Args:
            data: A serialized progress record from IPC or private storage.

        Returns:
            An independent progress record.
        """
        if not isinstance(data, dict) or data.keys() != cls.__dataclass_fields__.keys():
            raise ValueError("Invalid npm checkpoint fields")
        state = cls(**data)
        for key in ("identity", "publication", "run_id"):
            size = 32 if key == "run_id" else 64
            if not isinstance(data[key], str) or not re.fullmatch(rf"[a-f0-9]{{{size}}}", data[key]):
                raise ValueError("Invalid npm checkpoint identity")
        if state.phase not in ("initial", "catchup", "incremental") or state.scan_phase not in ("catalog", "rewrite", "reconcile", "local"):
            raise ValueError("Invalid npm checkpoint phase")
        for key in (
            "batch", "retry_at", "blocked_deletions", "last_seq", "target", "copied",
            "scan_count", "scan_started", "scan_completed", "scan_target", "root_offset", "scope_offset",
        ):
            _check_counter(data[key])
        if state.initial_seq is not None or state.phase != "initial":
            _check_counter(state.initial_seq)
        if state.revisit_seq is not None:
            _check_counter(state.revisit_seq)
            if state.phase != "catchup" or not state.initial_seq <= state.revisit_seq <= state.last_seq:
                raise ValueError("Invalid npm catch-up replay position")
        for cursor in (state.last_key, state.scan_cursor):
            if cursor != "":
                package_name(cursor)
        if not isinstance(state.retry, dict) or len(state.retry) > MAX_RETRIES:
            raise ValueError("Invalid npm retry queue")
        for name, retry in state.retry.items():
            package_name(name)
            if (not isinstance(retry, dict)
                    or retry.keys() != {"attempts", "since", "due", "revision", "deleted", "local_only", "observed"}
                    or any(type(retry[key]) is not bool for key in ("deleted", "local_only", "observed"))
                    or not isinstance(retry["revision"], str) or len(retry["revision"]) > 128
                    or (retry["observed"] and not retry["local_only"])
                    or (retry["local_only"] and retry["deleted"])):
                raise ValueError("Invalid npm retry entry")
            for key in ("attempts", "since", "due"):
                _check_counter(retry[key])
        if not isinstance(state.pending, dict) or len(state.pending) > MAX_DELETIONS:
            raise ValueError("Invalid npm deletion batch")
        if state.phase != "incremental" and state.pending:
            raise ValueError("Unexpected deletion during initial sync")
        for name, entry in state.pending.items():
            package_name(name)
            if not isinstance(entry, dict) or entry.keys() != {"revision", "deleted", "paths"}:
                raise ValueError("Invalid npm pending removal")
            if not isinstance(entry["paths"], list) or any(
                not isinstance(path, str) or len(path) > 255 or "/" in path or not path.endswith(".tgz")
                for path in entry["paths"]
            ):
                raise ValueError("Invalid npm pending filenames")
            if not isinstance(entry["revision"], str) or len(entry["revision"]) > 128 or type(entry["deleted"]) is not bool:
                raise ValueError("Invalid npm removal evidence")
        if sum(len(entry["paths"]) + int(not entry["revision"]) for entry in state.pending.values()) > MAX_DELETIONS:
            raise ValueError("Excessive pending removals")
        return cls(**asdict(state))

    @classmethod
    def start(cls, settings: Settings, saved: dict | None) -> "Progress":
        """Create a new run while preserving compatible progress.

        Args:
            settings: Current validated settings.
            saved: Previously persisted private state.

        Returns:
            The initial state to send to the worker.
        """
        run_id = uuid.uuid4().hex
        if not saved or saved.get("identity") != settings.identity:
            return cls(settings.identity, settings.publication, run_id)
        state = cls.load(saved)
        state.run_id = run_id
        state.batch = 0
        if state.publication != settings.publication:
            state.publication = settings.publication
            state.scan_phase = "rewrite"
            state.scan_cursor = ""
            state.root_offset = state.scope_offset = 0
            state.scan_started = state.scan_completed = state.scan_count = state.scan_target = 0
        return state


def _check_counter(value: object) -> None:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("Invalid npm checkpoint counter")
