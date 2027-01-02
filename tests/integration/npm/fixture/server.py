"""Controlled HTTPS npm registry and replication fixture."""

import base64
import hashlib
import io
import json
import ssl
import tarfile
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE = Path("/srv/npm-state")


def make_tarball(name: str, version: str, dependencies: dict[str, str] | None = None) -> bytes:
    """Build a small valid npm package archive."""
    package = {"name": name, "version": version, "dependencies": dependencies or {}}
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
    ("@test/dep", "1.0.0"): make_tarball("@test/dep", "1.0.0"),
}


def make_version(name: str, version: str) -> dict:
    """Return complete distribution metadata for one archive."""
    content = TARBALLS[(name, version)]
    basename = name.rsplit("/", 1)[-1]
    return {
        "name": name,
        "version": version,
        "dependencies": {"@test/dep": "1.0.0"} if name == "demo" else {},
        "dist": {
            "tarball": f"https://registry.npmjs.org/{name}/-/{basename}-{version}.tgz",
            "integrity": "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode(),
            "shasum": hashlib.sha1(content).hexdigest(),
        },
    }


PACKAGES = {
    "@test/dep": {
        "_id": "@test/dep", "name": "@test/dep", "_rev": "1-dep",
        "dist-tags": {"latest": "1.0.0"},
        "versions": {"1.0.0": make_version("@test/dep", "1.0.0")},
    },
    "demo": {
        "_id": "demo", "name": "demo", "_rev": "1-demo",
        "dist-tags": {"latest": "1.0.0"},
        "versions": {"1.0.0": make_version("demo", "1.0.0")},
    },
}
CHANGES = [
    {"seq": 1, "id": "@test/dep", "changes": [{"rev": "1-dep"}]},
    {"seq": 2, "id": "demo", "changes": [{"rev": "1-demo"}]},
]


class Handler(BaseHTTPRequestHandler):
    """Serve only the official endpoints consumed by the npm sync method."""

    def log_message(self, format: str, *args: object) -> None:
        """Write request records to the container log."""
        print(format % args, flush=True)

    def send_json(self, value: object, status: int = 200) -> None:
        """Send one bounded JSON response."""
        payload = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        """Serve bounded catalog reconciliation requests."""
        if self.path != "/registry/_all_docs":
            self.send_json({"error": "not_found"}, 404)
            return
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 256 * 1024:
            self.send_json({"error": "invalid_request"}, 400)
            return
        keys = json.loads(self.rfile.read(size))["keys"]
        rows = [self.catalog_row(name) for name in keys if name in PACKAGES]
        self.send_json({"total_rows": len(PACKAGES), "offset": 0, "rows": rows})

    def do_GET(self) -> None:
        """Route registry and replication requests by the TLS host name."""
        if (STATE / "deny").exists():
            self.send_json({"error": "fixture_offline"}, 503)
            return
        parsed = urllib.parse.urlsplit(self.path)
        host = self.headers.get("Host", "").split(":", 1)[0]
        if host == "replicate.npmjs.com":
            self.serve_replication(parsed)
        elif host == "registry.npmjs.org":
            self.serve_registry(parsed)
        else:
            self.send_json({"error": "unknown_host"}, 404)

    @staticmethod
    def catalog_row(name: str) -> dict:
        """Build one catalog row with the packument revision."""
        return {"id": name, "key": name, "value": {"rev": PACKAGES[name]["_rev"]}}

    def serve_replication(self, parsed: urllib.parse.SplitResult) -> None:
        """Serve root, finite catalog and finite changes endpoints."""
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path in ("/registry", "/registry/"):
            self.send_json({"db_name": "registry", "doc_count": 2, "update_seq": 2})
            return
        if parsed.path == "/registry/_all_docs":
            if (STATE / "pause").exists():
                (STATE / "waiting").touch()
                deadline = time.monotonic() + 30
                while (STATE / "pause").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
            start = json.loads(query.get("startkey", ['""'])[0])
            limit = min(int(query.get("limit", [1000])[0]), 10000)
            names = [name for name in sorted(PACKAGES) if name >= start][:limit]
            self.send_json({"total_rows": 2, "offset": 0,
                            "rows": [self.catalog_row(name) for name in names]})
            return
        if parsed.path == "/registry/_changes":
            since = int(query.get("since", [0])[0])
            limit = min(int(query.get("limit", [1000])[0]), 10000)
            results = [change for change in CHANGES if change["seq"] > since][:limit]
            self.send_json({"results": results,
                            "last_seq": results[-1]["seq"] if results else 2})
            return
        self.send_json({"error": "not_found"}, 404)

    def serve_registry(self, parsed: urllib.parse.SplitResult) -> None:
        """Serve full packuments and original tarball bytes."""
        path = urllib.parse.unquote(parsed.path).strip("/")
        if "/-/" in path and path.endswith(".tgz"):
            package, filename = path.split("/-/", 1)
            basename = package.rsplit("/", 1)[-1]
            version = filename.removeprefix(basename + "-").removesuffix(".tgz")
            content = TARBALLS.get((package, version))
            if content is None:
                self.send_json({"error": "not_found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        package = PACKAGES.get(path)
        if package is None:
            self.send_json({"error": "not_found"}, 404)
            return
        if parsed.query != "write=true":
            package = package.copy()
            if path == "demo":
                package["_rev"] = "0-stale"
            else:
                package.pop("_rev")
        self.send_json(package)


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/certs/server.crt", "/certs/server.key")
server = ThreadingHTTPServer(("0.0.0.0", 443), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
