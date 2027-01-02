"""End-to-end npm client tests against an isolated official-service fixture."""

import json
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from .helpers import latest_package_log_text, write_container_config

PACKAGE_ID = "npm"
UPSTREAM_IMAGE = "mirror-npm-upstream-e2e:latest"
CLIENT_IMAGE = "mirror-npm-client-e2e:latest"


@dataclass(frozen=True)
class NpmServices:
    """Names of resources owned by one npm integration test session."""

    upstream: str
    client: str
    certificates: str


def _run(*args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    """Run one bounded process."""
    return subprocess.run(
        list(args), check=check, capture_output=True, text=True, timeout=timeout,
    )


def _docker(*args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    """Run one bounded Docker CLI command."""
    return _run("docker", *args, check=check, timeout=timeout)


def _wait_healthy(container: str, timeout: float = 60) -> None:
    """Wait until a fixture container reports healthy."""
    deadline = time.monotonic() + timeout
    status = ""
    while time.monotonic() < deadline:
        result = _docker(
            "inspect", "--format", "{{.State.Health.Status}}", container,
            check=False, timeout=10,
        )
        status = result.stdout.strip()
        if result.returncode == 0 and status == "healthy":
            return
        if status == "unhealthy":
            break
        time.sleep(0.25)
    logs = _docker("logs", container, check=False, timeout=10).stdout
    raise TimeoutError(f"{container} health={status!r}: {logs}")


def _network_name() -> str:
    """Return the existing mirror integration network."""
    details = json.loads(_docker("inspect", "mirror").stdout)[0]
    networks = list(details["NetworkSettings"]["Networks"])
    if len(networks) != 1:
        raise AssertionError(f"expected one integration network, got {networks!r}")
    return networks[0]


def _client(services: NpmServices, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a command in the network-isolated Node client."""
    return _docker(
        "exec", "--user", "1000:1000",
        "-e", "NODE_EXTRA_CA_CERTS=/certs/ca.crt", services.client, *args,
        check=check,
    )


def _fixture_flag(services: NpmServices, name: str, present: bool, *, check: bool = True) -> None:
    """Create or remove one synchronization gate in the upstream fixture."""
    arguments = ["touch"] if present else ["rm", "-f"]
    _docker(
        "exec", services.upstream, *arguments, f"/srv/npm-state/{name}",
        check=check,
    )


def _wait_fixture_flag(services: NpmServices, name: str, timeout: float = 30) -> None:
    """Wait for the upstream fixture to create a synchronization marker."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = _docker(
            "exec", services.upstream, "test", "-e", f"/srv/npm-state/{name}",
            check=False, timeout=10,
        )
        if result.returncode == 0:
            return
        time.sleep(0.1)
    raise TimeoutError(f"fixture did not create {name!r}")


@pytest.fixture(scope="module")
def npm_services(docker_services: Any, project_root: Path, integration_tmp: Path) -> Iterator[NpmServices]:
    """Build and start isolated npm upstream and client containers."""
    del docker_services
    fixture = project_root / "tests" / "integration" / "npm" / "fixture"
    client = project_root / "tests" / "integration" / "npm" / "client"
    _docker("build", "-t", UPSTREAM_IMAGE, str(fixture), timeout=300)
    _docker("build", "-t", CLIENT_IMAGE, str(client), timeout=300)
    suffix = uuid4().hex[:12]
    services = NpmServices(
        upstream=f"mirror-npm-upstream-{suffix}",
        client=f"mirror-npm-client-{suffix}",
        certificates=f"mirror-npm-certificates-{suffix}",
    )
    ca_target = "/usr/local/share/ca-certificates/npm-fixture.crt"
    ca_path = integration_tmp / f"npm-fixture-ca-{suffix}.crt"
    old_ca_path = integration_tmp / f"npm-fixture-old-ca-{suffix}.crt"
    created_containers: list[str] = []
    created_volume = False
    installed_ca = False
    had_ca = False
    try:
        _docker("volume", "create", services.certificates)
        created_volume = True
        _docker(
            "run", "-d", "--name", services.upstream,
            "--network", _network_name(),
            "--network-alias", "registry.npmjs.org",
            "--network-alias", "replicate.npmjs.com",
            "-v", f"{services.certificates}:/certs", UPSTREAM_IMAGE,
        )
        created_containers.append(services.upstream)
        _wait_healthy(services.upstream)

        had_ca = _docker("exec", "mirror", "test", "-f", ca_target, check=False).returncode == 0
        if had_ca:
            _docker("cp", f"mirror:{ca_target}", str(old_ca_path))
        _docker("cp", f"{services.upstream}:/certs/ca.crt", str(ca_path))
        _docker("cp", str(ca_path), f"mirror:{ca_target}")
        installed_ca = True
        _docker("exec", "mirror", "update-ca-certificates")

        _docker(
            "run", "-d", "--name", services.client,
            "--network", "none", "--add-host", "mirror.test:127.0.0.1",
            "-v", f"{services.certificates}:/certs:ro",
            "-v", f"{integration_tmp / 'publish'}:/srv/publish:ro",
            CLIENT_IMAGE,
        )
        created_containers.append(services.client)
        _wait_healthy(services.client)
        yield services
    finally:
        if installed_ca:
            if had_ca:
                _docker("cp", str(old_ca_path), f"mirror:{ca_target}", check=False)
            else:
                _docker("exec", "mirror", "rm", "-f", ca_target, check=False)
            _docker("exec", "mirror", "update-ca-certificates", check=False)
        for container in reversed(created_containers):
            _docker("rm", "-f", container, check=False)
        if created_volume:
            _docker("volume", "rm", services.certificates, check=False)


def _provision_destination(mirror_stack: Any) -> None:
    """Provision the public root and destination-bound private state."""
    script = """
import json
from pathlib import Path

destination = Path('/srv/publish/npm')
private = Path('/srv/publish/.npm.npm')
destination.mkdir(mode=0o755)
private.mkdir(mode=0o700)
stat = destination.stat()
(private / 'identity.json').write_text(json.dumps({
    'dst': str(destination), 'dev': stat.st_dev, 'ino': stat.st_ino,
}, separators=(',', ':')))
"""
    result = mirror_stack.docker_exec("python3", "-c", script, check=False)
    assert result.returncode == 0, result.stderr


@pytest.fixture
def npm_stack(mirror_stack: Any, npm_services: NpmServices) -> Iterator[tuple[Any, NpmServices]]:
    """Configure one manual-only built-in npm package."""
    original = mirror_stack.docker_exec("cat", "/etc/mirror/config.json").stdout
    config = json.loads(original)
    config["packages"][PACKAGE_ID] = {
        "name": PACKAGE_ID,
        "id": PACKAGE_ID,
        "href": "/npm/",
        "synctype": "npm",
        "syncrate": "PUSH",
        "link": [],
        "settings": {
            "hidden": False,
            "src": "https://registry.npmjs.org",
            "dst": "/srv/publish/npm",
            "options": {"concurrency": 2, "scan_interval": "PT1S"},
        },
    }
    configured = False
    try:
        for flag in ("deny", "pause", "waiting"):
            _fixture_flag(npm_services, flag, False)
        _provision_destination(mirror_stack)
        configured = True
        write_container_config("mirror", json.dumps(config))
        mirror_stack.restart_process("master")
        mirror_stack.wait_for_master_ready()
        yield mirror_stack, npm_services
    finally:
        _fixture_flag(npm_services, "pause", False, check=False)
        _fixture_flag(npm_services, "deny", False, check=False)
        try:
            if configured:
                write_container_config("mirror", original)
                mirror_stack.restart_process("master")
                mirror_stack.wait_for_master_ready()
        finally:
            if configured:
                mirror_stack.docker_exec(
                    "rm", "-rf",
                    "/srv/publish/npm", "/srv/publish/.npm.npm",
                    "/var/log/mirror/packages/npm",
                    check=False,
                )


def _sync(mirror_stack: Any, timeout: float = 120) -> None:
    """Trigger one npm worker job and wait for a successful completion."""
    previous = mirror_stack.package_lastsync(PACKAGE_ID)
    mirror_stack.trigger_sync(PACKAGE_ID)
    try:
        mirror_stack.wait_for_new_active_sync(PACKAGE_ID, previous, timeout)
    except TimeoutError as exc:
        try:
            log = latest_package_log_text(mirror_stack, PACKAGE_ID)
        except AssertionError:
            log = "no completed package log"
        raise AssertionError(f"npm sync did not succeed: {log}") from exc


@pytest.mark.integration
def test_npm_client_installs_from_static_mirror_without_network(npm_stack: Any) -> None:
    """Cold install and official-lockfile ci consume only static mirror files."""
    mirror_stack, services = npm_stack
    _sync(mirror_stack)
    destination = mirror_stack.publish_dir / "npm"
    demo_archive = destination / "demo" / "-" / "demo-1.0.0.tgz"
    dep_archive = destination / "@test" / "dep" / "-" / "dep-1.0.0.tgz"
    assert demo_archive.is_file()
    assert dep_archive.is_file()

    metadata = json.loads((destination / "demo" / "index.json").read_text())
    assert metadata["versions"]["1.0.0"]["dist"]["tarball"] == (
        "https://mirror.test/npm/demo/-/demo-1.0.0.tgz"
    )
    scoped = _client(
        services,
        "node", "-e",
        "fetch('https://mirror.test/npm/@test%2fdep').then(async r=>{"
        "if(!r.ok||(await r.json()).name!=='@test/dep')process.exit(1)})",
    )
    assert scoped.returncode == 0

    network_mode = _docker(
        "inspect", "--format", "{{.HostConfig.NetworkMode}}", services.client,
    ).stdout.strip()
    assert network_mode == "none"
    assert _client(services, "id", "-u").stdout.strip() == "1000"
    _fixture_flag(services, "deny", True)
    try:
        _client(
            services,
            "sh", "-c",
            "rm -rf /tmp/install /tmp/ci /tmp/cache-install /tmp/cache-ci && "
            "mkdir /tmp/install /tmp/ci && cp /fixture/package.json /tmp/install/ && "
            "cp /fixture/package.json /fixture/package-lock.json /tmp/ci/",
        )
        install = _client(
            services,
            "npm", "install", "--prefix=/tmp/install",
            "--registry=https://mirror.test/npm/",
            "--cache=/tmp/cache-install", "--ignore-scripts", "--no-audit",
            "--fetch-retries=0",
        )
        assert "added 2 packages" in install.stdout

        before = _client(services, "sha256sum", "/tmp/ci/package-lock.json").stdout.split()[0]
        ci = _client(
            services,
            "npm", "ci", "--prefix=/tmp/ci",
            "--registry=https://mirror.test/npm/",
            "--cache=/tmp/cache-ci", "--ignore-scripts", "--no-audit",
            "--fetch-retries=0",
        )
        assert "added 2 packages" in ci.stdout
        after = _client(services, "sha256sum", "/tmp/ci/package-lock.json").stdout.split()[0]
        assert after == before
        _client(
            services,
            "node", "-e",
            "for(const root of ['/tmp/install','/tmp/ci']){"
            "if(require(root+'/node_modules/demo/package.json').version!=='1.0.0')process.exit(1);"
            "if(require(root+'/node_modules/@test/dep/package.json').version!=='1.0.0')process.exit(1)}",
        )
    finally:
        _fixture_flag(services, "deny", False)

    statuses = json.loads(_client(
        services,
        "node", "-e",
        "Promise.all(['/npm/.npm.npm/identity.json','/.npm.npm/identity.json']"
        ".map(p=>fetch('https://mirror.test'+p).then(r=>r.status)))"
        ".then(s=>console.log(JSON.stringify(s)))",
    ).stdout)
    assert statuses == [404, 404]
    versions = _client(
        services, "sh", "-c", "node --version && npm --version",
    ).stdout.splitlines()
    assert versions[0].startswith("v22.")


@pytest.mark.integration
def test_npm_worker_survives_master_restart(npm_stack: Any) -> None:
    """The worker-owned npm process keeps running while the master restarts."""
    mirror_stack, services = npm_stack
    _fixture_flag(services, "pause", True)
    previous = mirror_stack.package_lastsync(PACKAGE_ID)
    mirror_stack.trigger_sync(PACKAGE_ID)
    _wait_fixture_flag(services, "waiting")
    progress = mirror_stack.worker_progress(PACKAGE_ID)
    assert progress["syncing"]
    pid = progress["info"]["pid"]
    assert isinstance(pid, int) and pid > 0
    identity = (
        "from pathlib import Path; "
        f"proc = Path('/proc/{pid}'); "
        "fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split(); "
        "assert fields[0] not in ('Z', 'X'); "
        "print(fields[1], fields[19])"
    )

    def child_identity() -> str:
        result = mirror_stack.docker_exec("python3", "-c", identity, check=False)
        if result.returncode:
            journal = mirror_stack.docker_exec(
                "journalctl", "-u", "mirror-worker.service", "-n", "30", "--no-pager", check=False,
            )
            pytest.fail(f"Missing npm job {pid}: {result.stderr}\n{journal.stdout}")
        return result.stdout.strip()

    before = child_identity()
    mirror_stack.stop_process("master")
    try:
        # Check the original child and parent even if IPC is unavailable during shutdown.
        stopped = child_identity()
        assert stopped == before
        _fixture_flag(services, "pause", False)
    finally:
        mirror_stack.start_process("master")
    mirror_stack.wait_for_master_ready()
    mirror_stack.wait_for_new_active_sync(PACKAGE_ID, previous, 120)
    assert (mirror_stack.publish_dir / "npm" / "demo" / "index.json").is_file()
