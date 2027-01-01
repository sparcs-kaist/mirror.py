"""Build a bounded snapshot of real public packages for the npm HTTPS fixture."""

import base64
import hashlib
import json
import random
import re
import time
from contextlib import closing
from http.client import HTTPSConnection, HTTPException
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile


# Stratify the sample so every run covers scoped names and transitive installs.
_WITH_DEPENDENCIES = ("inflight", "is-even")
_SCOPED = ("@types/is-number", "@types/is-even", "@types/is-odd", "@types/isarray", "@types/color-name")
_SMALL = (
    "inherits", "isarray", "is-stream", "is-promise", "path-is-absolute", "path-key",
    "escape-string-regexp", "has-flag", "picocolors", "yocto-queue", "is-windows", "function-bind",
)
_DEPENDENCIES = {"once", "wrappy", "is-odd", "is-number", "kind-of", "is-buffer"}
_REGISTRY = "registry.npmjs.org"
_MAX_RESPONSE = 2 * 1024 * 1024
_MAX_TOTAL = 32 * 1024 * 1024
_MAX_REQUESTS = 256
_MAX_PACKAGES = 16
_MAX_VERSIONS = 32
_TIMEOUT = 120


def sample_roots(seed: int) -> list[str]:
    """Select ten distinct public package names.

    Args:
        seed: Reproducible seed for the sample.

    Returns:
        Ten roots, excluding packages pulled in as dependencies.
    """
    rng = random.Random(seed)
    return [rng.choice(_WITH_DEPENDENCIES), *rng.sample(_SCOPED, 2), *rng.sample(_SMALL, 7)]


class _Downloads:
    """Use one fixed TLS origin without following redirects or registry-provided URLs."""

    def __init__(self, connection: HTTPSConnection) -> None:
        self.connection = connection
        self.deadline = time.monotonic() + _TIMEOUT
        self.requests = 0
        self.size = 0

    def get(self, path: str) -> bytes:
        """Fetch a bounded response, retrying a dropped connection once."""
        for attempt in range(2):
            self.requests += 1
            if self.requests > _MAX_REQUESTS or time.monotonic() >= self.deadline:
                raise RuntimeError(f"npm sample exceeded request or time budget at {path}")
            try:
                self.connection.request("GET", "/" + path)
                with self.connection.getresponse() as response:
                    if response.status != 200:
                        raise RuntimeError(f"npm sample GET {path} returned HTTP {response.status}")
                    body = response.read(_MAX_RESPONSE + 1)
                break
            except (ConnectionError, TimeoutError, HTTPException):
                self.connection.close()
                if attempt:
                    raise
        self.size += len(body)
        if len(body) > _MAX_RESPONSE or self.size > _MAX_TOTAL:
            raise RuntimeError(f"npm sample exceeded download budget at {path}")
        return body


def _verify_archive(path: str, data: bytes, dist: dict) -> None:
    if "integrity" not in dist:
        if hashlib.sha1(data).hexdigest() != dist["shasum"]:
            raise ValueError(f"npm shasum mismatch for {path}")
        return
    tokens = dist["integrity"].split()
    for algorithm in ("sha512", "sha384", "sha256", "sha1"):
        if any(token.startswith(algorithm + "-") for token in tokens):
            digest = base64.b64encode(hashlib.new(algorithm, data).digest()).decode()
            if f"{algorithm}-{digest}" not in tokens:
                raise ValueError(f"npm integrity mismatch for {path}")
            return
    raise ValueError(f"Unsupported npm integrity for {path}")


def _collect_documents(downloads: _Downloads, roots: list[str]) -> dict[str, dict]:
    documents = {}
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in documents:
            continue
        if len(documents) >= _MAX_PACKAGES:
            raise ValueError("npm dependency graph exceeded the sample limit")
        document = json.loads(downloads.get(quote(name, safe="@")))
        if document["name"] != name or not 0 < len(document["versions"]) <= _MAX_VERSIONS:
            raise ValueError(f"Unexpected npm name or version count for {name}")
        if document["dist-tags"]["latest"] not in document["versions"]:
            raise ValueError(f"Missing latest version for {name}")
        documents[name] = document
        # Include dependencies of historical releases too. Let the real npm
        # client resolve version ranges against the mirrored graph.
        for version, item in document["versions"].items():
            if not re.fullmatch(r"[0-9A-Za-z.+-]+", version):
                raise ValueError(f"Unsafe npm version for {name}")
            for field in ("dependencies", "optionalDependencies", "peerDependencies"):
                for dependency, spec in (item.get(field) or {}).items():
                    if dependency not in _DEPENDENCIES or not re.fullmatch(r"[0-9.*xXv<>=~^| -]+", spec):
                        raise ValueError(f"Unexpected dependency in {name}@{version}: {dependency}@{spec}")
                    pending.append(dependency)
    return documents


def build_snapshot(path: Path, roots: list[str]) -> dict[str, dict]:
    """Fetch complete package histories and verified archives from public npm.

    Args:
        path: New test-local ZIP file. The fixture reads members without extraction.
        roots: Names chosen by sample_roots.

    Returns:
        Original metadata for the roots and their dependencies.
    """
    with closing(HTTPSConnection(_REGISTRY, timeout=10)) as connection, ZipFile(path, "x") as snapshot:
        downloads = _Downloads(connection)
        documents = _collect_documents(downloads, roots)
        catalog = {name: {"_rev": doc["_rev"]} for name, doc in documents.items()}
        snapshot.writestr("catalog.json", json.dumps(catalog))
        for name, document in documents.items():
            snapshot.writestr("registry/" + name, json.dumps(document))
            for version, item in document["versions"].items():
                archive = f"{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
                dist = item["dist"]
                if dist["tarball"] != f"https://{_REGISTRY}/{archive}":
                    raise ValueError(f"Unexpected npm tarball URL for {name}@{version}")
                data = downloads.get(archive)
                _verify_archive(archive, data, dist)
                snapshot.writestr("registry/" + archive, data)
    return documents
