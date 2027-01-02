#!/usr/bin/env python3
"""Build and verify a bounded live npm sample with the production publisher."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import random
import resource
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import AsyncIterator

import aiohttp

SEED = 20250308
REGISTRY = "https://registry.npmjs.org"
PREFIX = "https://mirror.test/npm/"
ROOTS = (
    "is-odd",
    "@sindresorhus/is",
    "@types/is-number",
    "is-number",
    "wrappy",
    "once",
    "inherits",
    "balanced-match",
    "concat-map",
    "path-is-absolute",
)
MAX_METADATA = 16 * 1024 * 1024
MAX_ARCHIVE = 8 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
TIME_LIMIT = 900


class LiveClient:
    """Bound official-registry downloads for the publication helper."""

    def __init__(self, session: aiohttp.ClientSession, deadline: float) -> None:
        self.session = session
        self.deadline = deadline
        self.total = 0

    def check(self) -> None:
        """Raise when the overall sample budget has expired."""
        if time.monotonic() >= self.deadline:
            raise TimeoutError("live sample exceeded its overall time limit")

    async def stream(self, url: str) -> AsyncIterator[bytes]:
        """Yield one bounded official archive response."""
        self.check()
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "registry.npmjs.org":
            raise ValueError(f"unexpected archive origin: {url}")
        size = 0
        async with self.session.get(url, allow_redirects=False) as response:
            response.raise_for_status()
            async for chunk in response.content.iter_chunked(128 * 1024):
                self.total += len(chunk)
                if self.total > MAX_TOTAL:
                    raise ValueError("sample exceeds aggregate limit")
                size += len(chunk)
                if size > MAX_ARCHIVE:
                    raise ValueError(f"archive exceeds {MAX_ARCHIVE} bytes: {url}")
                yield chunk


class Snapshot:
    """Serve captured bytes to the normal catalog and publication path."""

    def __init__(self, root: Path, revisions: dict[str, str], deadline: float) -> None:
        self.root = root
        self.revisions = revisions
        self.deadline = deadline

    def check(self) -> None:
        if time.monotonic() >= self.deadline:
            raise TimeoutError("sample budget exhausted")

    async def metadata(self, name: str, *, revalidate: bool = False) -> dict:
        filename = "revalidated.json" if revalidate else "index.json"
        return json.loads((self.root / name / filename).read_bytes())

    async def stream(self, url: str) -> AsyncIterator[bytes]:
        with (self.root / url.removeprefix(REGISTRY + "/")).open("rb") as stream:
            while block := stream.read(128 * 1024):
                yield block

    async def catalog(self, path: str = "") -> dict:
        if not path:
            return {"doc_count": len(self.revisions), "update_seq": len(self.revisions)}
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        start = json.loads(query.get("startkey", ['""'])[0])
        rows = [{"key": name, "id": name, "value": {"rev": self.revisions[name]}}
                for name in sorted(self.revisions) if name >= start]
        return {"rows": rows[:int(query["limit"][0])]}


def parse_arguments() -> argparse.Namespace:
    """Parse the live-sample command line."""
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--npm", default="npm")
    return parser.parse_args()


def run_npm_lock(npm: str, root: Path, versions: dict[str, str]) -> Path:
    """Create and preserve an official-registry lockfile for pinned roots."""
    project = root / "client"
    project.mkdir(parents=True)
    package = {
        "name": "mirror-npm-live-sample",
        "private": True,
        "version": "1.0.0",
        "dependencies": versions,
    }
    (project / "package.json").write_text(json.dumps(package, indent=2) + "\n", encoding="utf-8")
    environment = dict(os.environ)
    environment["npm_config_registry"] = REGISTRY + "/"
    subprocess.run(
        [npm, "install", "--package-lock-only", "--ignore-scripts", "--no-audit"],
        cwd=project,
        env=environment,
        check=True,
        timeout=180,
    )
    lock = project / "package-lock.json"
    shutil.copy2(lock, project / "package-lock.official.json")
    return lock


def collect_locked_versions(lock_path: Path) -> dict[str, set[str]]:
    """Return installed registry package versions from an npm v2/v3 lockfile."""
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    selected: dict[str, set[str]] = {}
    for path, item in lock.get("packages", {}).items():
        if not path.startswith("node_modules/") or "version" not in item:
            continue
        tail = path.rsplit("node_modules/", 1)[1]
        parts = tail.split("/")
        name = "/".join(parts[:2]) if tail.startswith("@") else parts[0]
        resolved = item.get("resolved", "")
        if not resolved.startswith(REGISTRY + "/"):
            raise ValueError(f"lockfile contains non-registry dependency {name}: {resolved}")
        selected.setdefault(name, set()).add(item["version"])
    return selected


async def fetch_json(session: aiohttp.ClientSession, name: str, *, revalidate: bool = False) -> dict:
    """Fetch one bounded full packument from the official registry."""
    encoded = urllib.parse.quote(name, safe="@")
    if revalidate:
        encoded += "?write=true"
    headers = {"Accept": "application/json"}
    async with session.get(f"{REGISTRY}/{encoded}", headers=headers, allow_redirects=False) as response:
        response.raise_for_status()
        chunks = bytearray()
        async for chunk in response.content.iter_chunked(128 * 1024):
            chunks.extend(chunk)
            if len(chunks) > MAX_METADATA:
                raise ValueError(f"metadata exceeds {MAX_METADATA} bytes: {name}")
        body = bytes(chunks)
    if len(body) > MAX_METADATA:
        raise ValueError(f"metadata exceeds {MAX_METADATA} bytes: {name}")
    document = json.loads(body)
    if document.get("name") != name or not isinstance(document.get("versions"), dict):
        raise ValueError(f"invalid packument identity: {name}")
    return document


def select_versions(document: dict, versions: set[str]) -> dict:
    """Build a dependency-only packument containing locked versions."""
    missing = versions - document["versions"].keys()
    if missing:
        raise ValueError(f"locked versions missing for {document['name']}: {sorted(missing)}")
    selected = json.loads(json.dumps(document))
    selected["versions"] = {version: document["versions"][version] for version in sorted(versions)}
    selected["dist-tags"] = {
        tag: version for tag, version in document.get("dist-tags", {}).items() if version in versions
    }
    if not selected["dist-tags"]:
        selected["dist-tags"] = {"latest": sorted(versions)[-1]}
    selected["time"] = {
        key: value for key, value in document.get("time", {}).items()
        if key in versions or key in ("created", "modified")
    }
    return selected


def rewritten_document(document: dict) -> dict:
    """Return the expected local document after archive URL substitution."""
    expected = json.loads(json.dumps(document))
    for version in expected["versions"].values():
        url = version["dist"]["tarball"]
        path = urllib.parse.urlsplit(url).path.lstrip("/")
        version["dist"]["tarball"] = urllib.parse.urljoin(PREFIX, path)
    return expected


def package_path(root: Path, name: str) -> Path:
    """Return a public package directory from a validated npm name."""
    pieces = name.split("/")
    if len(pieces) > 2 or any(not piece or piece in (".", "..") for piece in pieces):
        raise ValueError(f"unsafe package name: {name}")
    return root.joinpath(*pieces)


def provision_destination(destination: Path) -> None:
    """Provision the explicit destination marker required by Store."""
    destination.mkdir(parents=True, exist_ok=False)
    private = destination.parent / f".{destination.name}.npm"
    private.mkdir(mode=0o700)
    stat = destination.stat()
    marker = {"dst": str(destination.resolve()), "dev": stat.st_dev, "ino": stat.st_ino}
    (private / "identity.json").write_text(json.dumps(marker) + "\n", encoding="utf-8")


def strongest_integrity(value: str) -> tuple[str, bytes]:
    """Select the strongest supported SRI value."""
    strength = {"sha512": 3, "sha384": 2, "sha256": 1}
    supported: list[tuple[int, str, bytes]] = []
    for token in value.split():
        algorithm, separator, encoded = token.partition("-")
        if separator and algorithm in strength:
            supported.append((strength[algorithm], algorithm, base64.b64decode(encoded)))
    if not supported:
        raise ValueError("missing supported integrity")
    _, algorithm, digest = max(supported)
    return algorithm, digest


def verify_archives(destination: Path, documents: dict[str, dict]) -> tuple[int, int]:
    """Verify every selected archive against upstream integrity metadata."""
    total = 0
    count = 0
    for name, document in documents.items():
        for version in document["versions"].values():
            dist = version["dist"]
            path = urllib.parse.urlsplit(dist["tarball"]).path.lstrip("/")
            archive = destination / path
            data = archive.read_bytes()
            if "integrity" in dist:
                algorithm, expected = strongest_integrity(dist["integrity"])
            else:
                algorithm, expected = "sha1", bytes.fromhex(dist["shasum"])
            if hashlib.new(algorithm, data).digest() != expected:
                raise ValueError(f"archive fidelity failure: {name}@{version['version']}")
            count += 1
            total += len(data)
    if total > MAX_TOTAL:
        raise ValueError(f"sample exceeds {MAX_TOTAL} total archive bytes")
    return count, total


async def build_sample(output: Path, npm: str) -> dict:
    """Build the bounded sample and return its reproducibility report."""
    from mirror.sync.npm import Client, Store, Sync, archive_paths

    started = time.monotonic()
    deadline = started + TIME_LIMIT
    timeout = aiohttp.ClientTimeout(total=120, connect=15, sock_read=30)
    connector = aiohttp.TCPConnector(limit=8)
    headers = {"User-Agent": "mirror-npm-live-sample/0.1"}
    async with aiohttp.ClientSession(timeout=timeout, connector=connector, headers=headers) as session:
        ordered_roots = list(ROOTS)
        random.Random(SEED).shuffle(ordered_roots)
        roots = {name: await fetch_json(session, name) for name in ordered_roots}
        versions = {name: document["dist-tags"]["latest"] for name, document in roots.items()}
        lock_path = run_npm_lock(npm, output, versions)
        graph = collect_locked_versions(lock_path)
        documents: dict[str, dict] = {}
        for name, selected_versions in graph.items():
            document = roots.get(name) or await fetch_json(session, name)
            documents[name] = document if name in roots else select_versions(document, selected_versions)

        destination = output / "publish"
        provision_destination(destination)
        client = LiveClient(session, deadline)
        snapshot = output / "snapshot"
        with Store(destination) as store:
            registry = Client(store, session, deadline)
            revisions = await registry.lookup(list(documents))
            if revisions.keys() != documents.keys():
                raise ValueError("missing live catalog rows")
            (output / "catalog.json").write_text(json.dumps(revisions, indent=2))
            revalidated = []
            for name, doc in documents.items():
                directory = package_path(snapshot, name)
                (directory / "-").mkdir(parents=True)
                (directory / "index.json").write_text(json.dumps(doc))
                if doc.get("_rev") != revisions[name]:
                    client.check()
                    fresh = await fetch_json(session, name, revalidate=True)
                    doc = fresh if name in roots else select_versions(fresh, graph[name])
                    (directory / "revalidated.json").write_text(json.dumps(doc))
                    documents[name] = doc
                    revalidated.append(name)
                if doc.get("_rev") != revisions[name]:
                    continue
                for relative in sorted(archive_paths(doc)):
                    client.check()
                    with (snapshot / relative).open("xb") as stream:
                        async for chunk in client.stream(REGISTRY + "/" + relative):
                            stream.write(chunk)

            sync = Sync(store, Snapshot(snapshot, revisions, deadline), PREFIX, 4)
            await sync.synchronize()
            pending = {row[0] for row in store.db.execute("SELECT name FROM retry")}
            published = {name for name in documents if (destination / name / "index.json").is_file()}
            if pending or published != documents.keys() or not store.get("catchup_complete"):
                raise ValueError(f"incomplete official catalog replay, pending: {sorted(pending)}")
            if await registry.lookup(list(documents)) != revisions:
                raise ValueError("catalog changed during sample")
            for doc in documents.values():
                for relative in archive_paths(doc):
                    if (destination / relative).read_bytes() != (snapshot / relative).read_bytes():
                        raise ValueError(f"archive differs from snapshot: {relative}")

        for name, document in documents.items():
            local = json.loads((package_path(destination, name) / "index.json").read_text(encoding="utf-8"))
            if local != rewritten_document(document):
                raise ValueError(f"packument fidelity failure: {name}")
        archive_count, archive_bytes = verify_archives(destination, documents)

    report = {
        "seed": SEED,
        "official_catalog_published": sorted(published),
        "official_catalog_deferred": sorted(pending),
        "official_catalog_revalidated": sorted(revalidated),
        "client_fixture": "official catalog with captured registry revalidation responses",
        "root_versions": versions,
        "root_all_versions": {name: len(documents[name]["versions"]) for name in roots},
        "dependency_versions": {name: sorted(items) for name, items in sorted(graph.items())},
        "dependency_fixture": "locked versions only for non-root dependencies",
        "archive_count": archive_count,
        "archive_bytes": archive_bytes,
        "metadata_limit": MAX_METADATA,
        "archive_limit": MAX_ARCHIVE,
        "total_limit": MAX_TOTAL,
        "time_limit_seconds": TIME_LIMIT,
        "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "npm_version": subprocess.check_output([npm, "--version"], text=True).strip(),
        "public_prefix": PREFIX,
    }
    (output / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def main() -> None:
    """Run the bounded live sample."""
    arguments = parse_arguments()
    output = arguments.output.resolve()
    if output.exists():
        raise SystemExit(f"output already exists: {output}")
    output.mkdir(parents=True)
    try:
        report = asyncio.run(build_sample(output, arguments.npm))
    except BaseException:
        (output / "FAILED").touch()
        raise
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
