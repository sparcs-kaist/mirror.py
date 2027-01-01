"""Small HTTPS npm registry and replication fixture for integration tests."""

import base64
import hashlib
import io
import json
import os
import ssl
import sys
import tarfile
import tempfile
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zipfile import ZipFile

STATE_PATH = Path("/srv/npm-state/version")
SAMPLE_PATH = Path("/tmp/npm-sample.zip")
REGISTRY_HOST = "registry.npmjs.org"
REPLICATION_HOST = "replicate.npmjs.com"


def make_tarball(name: str, version: str, dependencies: dict[str, str] | None = None) -> bytes:
    """Build one deterministic-enough npm package archive."""
    package = {
        "name": name,
        "version": version,
        "description": "mirror.py integration fixture",
        "dependencies": dependencies or {},
    }
    payload = json.dumps(package, sort_keys=True).encode()
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        info = tarfile.TarInfo("package/package.json")
        info.size = len(payload)
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(payload))
    return output.getvalue()


TARBALLS = {
    ("demo", "1.0.0"): make_tarball("demo", "1.0.0", {"@test/dep": "1.0.0"}),
    ("demo", "2.0.0"): make_tarball("demo", "2.0.0", {"@test/dep": "1.0.0"}),
    ("@test/dep", "1.0.0"): make_tarball("@test/dep", "1.0.0"),
}


def package_version(name: str, version: str) -> dict:
    """Return metadata for one fixture version."""
    content = TARBALLS[(name, version)]
    filename = f"{name.rsplit('/', 1)[-1]}-{version}.tgz"
    return {
        "name": name,
        "version": version,
        "dependencies": {"@test/dep": "1.0.0"} if name == "demo" else {},
        "dist": {
            "tarball": f"https://{REGISTRY_HOST}/{name}/-/{filename}",
            "integrity": "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode(),
            "shasum": hashlib.sha1(content).hexdigest(),
        },
    }


def state_name() -> str:
    """Read the active fixture generation."""
    return STATE_PATH.read_text().strip()


def state_data(name: str | None = None) -> tuple[int, dict[str, dict], list[dict]]:
    """Return update sequence, packuments and change records for a generation."""
    current = name or state_name()
    if current == "sample":
        with ZipFile(SAMPLE_PATH) as snapshot:
            catalog = json.loads(snapshot.read("catalog.json"))
        return len(catalog), catalog, []
    dep = {
        "name": "@test/dep",
        "_rev": "1-dep",
        "dist-tags": {"latest": "1.0.0"},
        "versions": {"1.0.0": package_version("@test/dep", "1.0.0")},
    }
    demo_v1 = package_version("demo", "1.0.0")
    demo_v2 = package_version("demo", "2.0.0")
    if current == "v1":
        packages = {
            "@test/dep": dep,
            "demo": {
                "name": "demo", "_rev": "1-demo",
                "dist-tags": {"latest": "1.0.0"},
                "versions": {"1.0.0": demo_v1},
            },
        }
        return 2, packages, [
            {"seq": 1, "id": "@test/dep", "changes": [{"rev": "1-dep"}]},
            {"seq": 2, "id": "demo", "changes": [{"rev": "1-demo"}]},
        ]
    if current == "v2":
        packages = {
            "@test/dep": dep,
            "demo": {
                "name": "demo", "_rev": "2-demo",
                "dist-tags": {"latest": "2.0.0"},
                "versions": {"1.0.0": demo_v1, "2.0.0": demo_v2},
            },
        }
        _, _, changes = state_data("v1")
        return 3, packages, changes + [
            {"seq": 3, "id": "demo", "changes": [{"rev": "2-demo"}]},
        ]
    if current == "unpublished":
        packages = {
            "@test/dep": dep,
            "demo": {
                "name": "demo", "_rev": "3-demo",
                "dist-tags": {"latest": "2.0.0"},
                "versions": {"2.0.0": demo_v2},
            },
        }
        _, _, changes = state_data("v2")
        return 4, packages, changes + [
            {"seq": 4, "id": "demo", "changes": [{"rev": "3-demo"}]},
        ]
    if current == "removed":
        _, _, changes = state_data("unpublished")
        return 5, {"@test/dep": dep}, changes + [
            {"seq": 5, "id": "demo", "changes": [{"rev": "4-demo"}], "deleted": True},
        ]
    raise ValueError(f"unknown fixture state: {current}")


def json_query(value: str | None, default: object = None) -> object:
    """Parse one CouchDB-style JSON query value."""
    if value is None:
        return default
    return json.loads(value)


class Handler(BaseHTTPRequestHandler):
    """Serve official npm registry and replication endpoints."""

    server_version = "npm-fixture/1"

    def log_message(self, format: str, *args: object) -> None:
        print(f"{self.address_string()} {format % args}", flush=True)

    def send_json(self, data: object, status: int = 200) -> None:
        """Send a compact JSON response."""
        payload = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        """Route one fixture request by TLS host."""
        if Path("/srv/npm-state/deny").exists():
            self.send_json({"error": "fixture_offline"}, 503)
            return
        host = self.headers.get("Host", "").split(":", 1)[0]
        parsed = urllib.parse.urlsplit(self.path)
        if host == REPLICATION_HOST:
            self.serve_replication(parsed)
            return
        if host == REGISTRY_HOST:
            self.serve_registry(parsed)
            return
        self.send_json({"error": "unknown host"}, 404)

    def do_POST(self) -> None:
        """Accept batched key lookups only on the replication catalog."""
        if self.path != "/registry/_all_docs" or self.headers.get("Host", "").split(":", 1)[0] != REPLICATION_HOST:
            self.send_json({"error": "unknown endpoint"}, 404)
            return
        self.do_GET()

    def serve_replication(self, parsed: urllib.parse.SplitResult) -> None:
        """Serve the supported replication API subset."""
        sequence, packages, changes = state_data()
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path in {"/registry", "/registry/"}:
            self.send_json({"db_name": "registry", "doc_count": len(packages), "update_seq": sequence})
            return
        if parsed.path == "/registry/_all_docs":
            gate = STATE_PATH.with_name("pause")
            if gate.exists():
                STATE_PATH.with_name("waiting").touch()
                deadline = time.monotonic() + 25
                while gate.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 256 * 1024 or self.headers.get_content_type() != "application/json":
                    self.send_json({"error": "invalid lookup"}, 400)
                    return
                keys = json.loads(self.rfile.read(size))["keys"]
                names = [name for name in keys if name in packages]
            elif "keys" in query:
                self.send_json({"error": "use POST for keys"}, 400)
                return
            else:
                names = sorted(packages)
                key = json_query(query.get("key", [None])[0])
                if key is not None:
                    names = [key] if key in packages else []
                start = json_query(query.get("startkey", [None])[0], "")
                names = [name for name in names if name >= start]
            limit = min(int(query.get("limit", [1000])[0]), 10000)
            rows = [
                {"id": name, "key": name, "value": {"rev": packages[name]["_rev"]}}
                for name in names[:limit]
            ]
            self.send_json({"total_rows": len(packages), "offset": 0, "rows": rows})
            return
        if parsed.path == "/registry/_changes":
            since = int(query.get("since", [0])[0])
            limit = min(int(query.get("limit", [1000])[0]), 10000)
            results = [change for change in changes if change["seq"] > since][:limit]
            last_seq = results[-1]["seq"] if results else sequence
            self.send_json({"results": results, "last_seq": last_seq})
            return
        self.send_json({"error": "not_found"}, 404)

    def serve_registry(self, parsed: urllib.parse.SplitResult) -> None:
        """Serve packuments and tarballs."""
        path = urllib.parse.unquote(parsed.path).strip("/")
        if state_name() == "sample":
            # Only exact registry entries are served. Never extract the ZIP.
            with ZipFile(SAMPLE_PATH) as snapshot:
                try:
                    content = snapshot.read("registry/" + path)
                except KeyError:
                    self.send_json({"error": "not_found"}, 404)
                    return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream" if path.endswith(".tgz") else "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        _, packages, _ = state_data()
        if "/-/" in path and path.endswith(".tgz"):
            package_name, filename = path.split("/-/", 1)
            version = filename.removeprefix(package_name.rsplit("/", 1)[-1] + "-").removesuffix(".tgz")
            content = TARBALLS.get((package_name, version))
            if content is None:
                self.send_json({"error": "not_found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        package = packages.get(path)
        if package is None:
            self.send_json({"error": "not_found"}, 404)
            return
        self.send_json(package)


def set_state(name: str) -> None:
    """Atomically select a fixture generation."""
    state_data(name)
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=STATE_PATH.parent, prefix="version.")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(name + "\n")
        os.replace(temporary, STATE_PATH)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def serve() -> None:
    """Run the HTTPS fixture."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/certs/server.crt", "/certs/server.key")
    server = ThreadingHTTPServer(("0.0.0.0", 443), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "set":
        set_state(sys.argv[2])
    elif sys.argv[1:] == ["serve"]:
        serve()
    else:
        raise SystemExit("usage: server.py serve | server.py set STATE")
