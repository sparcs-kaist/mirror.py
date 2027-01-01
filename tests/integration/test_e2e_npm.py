"""End-to-end npm full-mirror tests against an isolated HTTPS registry."""

import json
import os
import secrets
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from .helpers import latest_package_log_text, run_fixture_python, write_container_config
from .npm_snapshot import build_snapshot, sample_roots

PACKAGE_ID = "npm"
FIXTURE_CONTAINER = "npm-fixture"
CLIENT_CONTAINER = "npm-client"


def _set_fixture_state(state: str) -> None:
    """Select one atomic fixture registry generation."""
    subprocess.run(
        ["docker", "exec", FIXTURE_CONTAINER, "python", "/server.py", "set", state],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _set_fixture_offline(offline: bool) -> None:
    """Enable or disable the fixture's upstream failure gate."""
    script = (
        "import pathlib; "
        "p=pathlib.Path('/srv/npm-state/deny'); "
        + ("p.touch()" if offline else "p.unlink(missing_ok=True)")
    )
    run_fixture_python(FIXTURE_CONTAINER, script)


def _wait_for_completion(mirror_stack: Any, previous_lastsync: float, timeout: float = 120) -> float:
    """Wait for one new successful npm sync."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = mirror_stack.package_status(PACKAGE_ID)
        lastsync = mirror_stack.package_lastsync(PACKAGE_ID)
        if status == "ACTIVE" and lastsync > previous_lastsync:
            return lastsync
        if status == "ERROR" and lastsync > previous_lastsync:
            raise AssertionError(
                f"npm sync failed: {latest_package_log_text(mirror_stack, PACKAGE_ID)}"
            )
        time.sleep(0.25)
    raise TimeoutError(
        f"npm sync did not complete in {timeout}s: "
        f"status={mirror_stack.package_status(PACKAGE_ID)!r}, "
        f"lastsync={mirror_stack.package_lastsync(PACKAGE_ID)!r}"
    )


def _sync(mirror_stack: Any, timeout: float = 120) -> float:
    """Trigger and wait for one successful npm generation."""
    previous = mirror_stack.package_lastsync(PACKAGE_ID)
    mirror_stack.trigger_sync(PACKAGE_ID)
    return _wait_for_completion(mirror_stack, previous, timeout)


def _run_client(*args: str, check: bool = True, user: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run a bounded command in the isolated npm client container."""
    return subprocess.run(
        ["docker", "exec", *(["--user", user] if user else []), CLIENT_CONTAINER, *args],
        check=check,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _assert_ready_state(mirror_stack: Any) -> None:
    """Assert persisted npm state reached steady incremental mode."""
    package = mirror_stack.stat_json()["packages"][PACKAGE_ID]
    npm_state = package["status"]["statusinfo"]["npm"]
    assert npm_state["phase"] == "incremental"


def _npm_progress(mirror_stack: Any) -> dict[str, Any]:
    """Return the persisted private progress for the configured npm mirror."""
    package = mirror_stack.stat_json()["packages"][PACKAGE_ID]
    return package["status"]["statusinfo"]["npm"]


def _checkpoint_snapshot(mirror_stack: Any, run_id: str) -> dict[str, Any] | None:
    """Read one npm-private checkpoint directory through the container."""
    script = r'''import json, stat, sys
from pathlib import Path

root = Path("/run/mirror-npm")
matches = [path for path in root.iterdir() if path.is_dir() and path.name.endswith("-" + sys.argv[1])]
if not matches:
    raise SystemExit(3)
assert len(matches) == 1, matches
run = matches[0]
pending = run / "request" / "pending.json"

def details(path):
    value = path.stat(follow_symlinks=False)
    assert stat.S_ISDIR(value.st_mode) if path.is_dir() else stat.S_ISREG(value.st_mode)
    return {"mode": stat.S_IMODE(value.st_mode), "uid": value.st_uid, "gid": value.st_gid}

result = {
    "path": str(run),
    "root": details(root),
    "run": details(run),
    "request": details(run / "request"),
    "init": details(run / "init.json"),
    "ack": details(run / "ack.json") if (run / "ack.json").exists() else None,
    "pending_file": details(pending) if pending.exists() else None,
    "pending": json.loads(pending.read_text()) if pending.exists() else None,
}
print(json.dumps(result))'''
    result = mirror_stack.docker_exec("python", "-c", script, run_id, check=False)
    if result.returncode == 3:
        return None
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _wait_for_pending_checkpoint(mirror_stack: Any, run_id: str, timeout: float = 10) -> dict[str, Any]:
    """Wait until the npm subprocess publishes one private checkpoint request."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = _checkpoint_snapshot(mirror_stack, run_id)
        if snapshot is not None and snapshot["pending"] is not None:
            return snapshot
        time.sleep(0.1)
    raise TimeoutError(f"npm checkpoint request for run {run_id} did not appear")


def _run_maintenance(mirror_stack: Any, mode: str) -> None:
    """Run one npm standalone maintenance mode inside the mirror container."""
    result = mirror_stack.docker_exec(
        "mirror", "standalone", "npm",
        "--config", "/etc/mirror/config.json",
        "--id", PACKAGE_ID,
        "--option", f"mode={mode}",
        check=False,
    )
    assert result.returncode == 0, (
        f"npm {mode} failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    )


def _assert_private_storage_is_not_served(mirror_stack: Any) -> None:
    """Verify private lock, marker and staging exist but have no HTTP mapping."""
    private = "/srv/publish/.npm-private"
    mirror_stack.docker_exec("test", "-f", f"{private}/owner.json")
    mirror_stack.docker_exec("test", "-f", f"{private}/lock")
    mirror_stack.docker_exec("test", "-d", f"{private}/staging")
    paths = [
        "/.npm-private/owner.json",
        "/.npm-private/lock",
        "/.npm-private/staging/",
        "/npm/.npm-private/owner.json",
        "/npm/%2e%2e/.npm-private/owner.json",
    ]
    script = (
        "Promise.all(JSON.parse(process.argv[1]).map(p=>"
        "fetch('https://mirror.test'+p).then(r=>r.status)))"
        ".then(s=>{console.log(JSON.stringify(s));if(s.some(x=>x!==404))process.exit(1)})"
    )
    result = _run_client("node", "-e", script, json.dumps(paths), check=False)
    assert result.returncode == 0, (
        f"private npm storage was exposed: stdout={result.stdout!r} "
        f"stderr={result.stderr!r}"
    )


def _assert_cold_client_install() -> None:
    """Install and reproduce the fixture dependency graph from cold caches."""
    _run_client(
        "node", "-e",
        "Promise.all(['demo','@test%2fdep'].map(async path=>{"
        "const r=await fetch('https://mirror.test/npm/'+path);"
        "if(!r.ok||!r.headers.get('content-type')?.startsWith('application/json'))process.exit(1);"
        "const doc=await r.json();if(doc.name!==decodeURIComponent(path))process.exit(1)}))",
    )
    prepare = _run_client(
        "sh", "-c",
        "rm -rf /tmp/npm-e2e /tmp/npm-cache-install /tmp/npm-cache-ci /tmp/npm-cache-legacy && "
        "mkdir -p /tmp/npm-e2e && cd /tmp/npm-e2e && npm init -y >/dev/null",
    )
    assert prepare.returncode == 0

    _set_fixture_offline(True)
    try:
        install = _run_client(
            "npm", "install", "demo@1.0.0",
            "--prefix=/tmp/npm-e2e",
            "--registry=https://mirror.test/npm/",
            "--cache=/tmp/npm-cache-install",
            "--ignore-scripts", "--no-audit", "--fetch-retries=0",
        )
        assert "added 2 packages" in install.stdout
        _run_client(
            "node", "-e",
            "const d=require('/tmp/npm-e2e/node_modules/demo/package.json');"
            "const s=require('/tmp/npm-e2e/node_modules/@test/dep/package.json');"
            "if(d.version!=='1.0.0'||s.version!=='1.0.0')process.exit(1)",
        )
        lock = json.loads(_run_client("cat", "/tmp/npm-e2e/package-lock.json").stdout)
        urls = {entry["resolved"] for entry in lock["packages"].values() if "resolved" in entry}
        assert urls == {
            "https://mirror.test/npm/demo/-/demo-1.0.0.tgz",
            "https://mirror.test/npm/@test/dep/-/dep-1.0.0.tgz",
        }

        _run_client("rm", "-rf", "/tmp/npm-e2e/node_modules")
        ci = _run_client(
            "npm", "ci",
            "--prefix=/tmp/npm-e2e",
            "--registry=https://mirror.test/npm/",
            "--cache=/tmp/npm-cache-ci",
            "--ignore-scripts", "--no-audit", "--fetch-retries=0",
        )
        assert "added 2 packages" in ci.stdout

        # Reproduce a lockfile made before switching to a prefixed mirror.
        _run_client(
            "node", "-e",
            "const fs=require('fs'),p='/tmp/npm-e2e/package-lock.json';"
            "fs.writeFileSync(p,fs.readFileSync(p,'utf8').replaceAll("
            "'https://mirror.test/npm/','https://registry.npmjs.org/'))",
        )
        legacy = _run_client(
            "npm", "ci", "--prefix=/tmp/npm-e2e", "--registry=https://mirror.test/npm/",
            "--cache=/tmp/npm-cache-legacy", "--ignore-scripts", "--no-audit", "--fetch-retries=0",
        )
        assert "added 2 packages" in legacy.stdout
    finally:
        _set_fixture_offline(False)


@pytest.fixture
def npm_stack(mirror_stack: Any) -> Iterator[Any]:
    """Install a manual-only npm package for the duration of this test."""
    _set_fixture_offline(False)
    _set_fixture_state("v1")
    original = mirror_stack.docker_exec("cat", "/etc/mirror/config.json").stdout
    config = json.loads(original)
    config["packages"][PACKAGE_ID] = {
        "name": PACKAGE_ID, "id": PACKAGE_ID, "href": "/npm", "link": [],
        "synctype": "npm", "syncrate": "PT0S",
        "settings": {
            "hidden": False, "src": "https://registry.npmjs.org",
            "dst": f"/srv/publish/{PACKAGE_ID}",
            "options": {"concurrency": 2, "scan_interval": "PT1S"},
        },
    }
    try:
        write_container_config("mirror", json.dumps(config))
        mirror_stack.docker_exec("mirror", "config", "reload")
        yield mirror_stack
    finally:
        write_container_config("mirror", original)
        mirror_stack.docker_exec("mirror", "config", "reload")


@contextmanager
def _serve_public_sample(snapshot: Path) -> Iterator[None]:
    """Expose a completed sample only for this test and restore the synthetic registry."""
    target = "/tmp/npm-sample.zip"
    try:
        subprocess.run(["docker", "cp", str(snapshot), f"{FIXTURE_CONTAINER}:{target}"], check=True, timeout=30)
        _set_fixture_state("sample")
        yield
    finally:
        _set_fixture_offline(False)
        _set_fixture_state("v1")
        run_fixture_python(FIXTURE_CONTAINER, "import sys; from pathlib import Path; Path(sys.argv[1]).unlink(missing_ok=True)", target)


def _assert_public_sample(destination: Path, snapshot: Path, documents: dict[str, dict]) -> None:
    """Compare all published versions to the verified upstream bytes and metadata."""
    with ZipFile(snapshot) as upstream:
        for name, original in documents.items():
            expected = deepcopy(original)
            for item in expected["versions"].values():
                dist = item["dist"]
                path = dist["tarball"].removeprefix("https://registry.npmjs.org/")
                dist["tarball"] = f"https://mirror.test/npm/{path}"
                assert (destination / path).read_bytes() == upstream.read("registry/" + path), path
            assert json.loads((destination / name / "index.json").read_bytes()) == expected, name


def _install_public_sample(roots: dict[str, str], documents: dict[str, dict]) -> None:
    """Install from the static mirror as an unprivileged user with two empty caches."""
    directory = _run_client("mktemp", "-d", "/tmp/npm-sample.XXXXXXXX", user="node").stdout.strip()
    registry = "https://mirror.test/npm/"
    try:
        _run_client(
            "node", "-e", "require('fs').writeFileSync(process.argv[1], process.argv[2])",
            f"{directory}/package.json", json.dumps({"private": True, "dependencies": roots}), user="node",
        )
        for command in ("install", "ci"):
            options = (
                f"--prefix={directory}", f"--registry={registry}", f"--cache={directory}/cache-{command}",
                "--ignore-scripts", "--no-audit", "--no-fund", "--fetch-retries=0",
            )
            installed = _run_client("npm", command, *options, user="node", check=False)
            assert installed.returncode == 0, installed.stderr
            listing = _run_client("npm", "ls", "--all", "--json", *options, user="node", check=False)
            assert listing.returncode == 0, listing.stderr
            tree = json.loads(listing.stdout)
            assert {name: item["version"] for name, item in tree["dependencies"].items()} == roots
            lock = json.loads(_run_client("cat", f"{directory}/package-lock.json", user="node").stdout)
            packages = lock["packages"]
            assert packages[""]["dependencies"] == roots
            assert len(packages) > len(roots) + 1  # At least one transitive dependency.
            for location, item in packages.items():
                if location:
                    name = location.rsplit("node_modules/", 1)[1]
                    dist = documents[name]["versions"][item["version"]]["dist"]
                    path = dist["tarball"].removeprefix("https://registry.npmjs.org/")
                    assert item["resolved"] == registry + path
            if command == "install":
                _run_client("rm", "-rf", f"{directory}/node_modules", user="node")
    finally:
        _run_client("rm", "-rf", directory, user="node")


@pytest.mark.integration
def test_npm_mirrors_ten_random_public_packages(npm_stack: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Mirror ten random roots from a small public pool and install their dependency trees."""
    seed = int(os.environ.get("NPM_LIVE_SEED", secrets.randbits(32)))
    names = sample_roots(seed)
    assert len(set(names)) == 10
    snapshot = tmp_path / "sample.zip"
    with capsys.disabled():
        print(f"\nNPM_LIVE_SEED={seed} roots={names}", flush=True)
    documents = build_snapshot(snapshot, names)
    roots = {name: documents[name]["dist-tags"]["latest"] for name in names}
    with capsys.disabled():
        print(f"npm versions={roots} dependencies={sorted(documents.keys() - roots.keys())}", flush=True)
    with _serve_public_sample(snapshot):
        _sync(npm_stack)
        progress = _npm_progress(npm_stack)
        assert progress["phase"] == "incremental" and not progress["retry"]
        assert progress["copied"] == len(documents)
        _assert_public_sample(npm_stack.publish_dir / PACKAGE_ID, snapshot, documents)
        _set_fixture_offline(True)
        _install_public_sample(roots, documents)


@pytest.mark.integration
def test_npm_static_mirror_updates_repairs_and_removes(npm_stack: Any) -> None:
    """A real daemon sync produces a cold-installable and repairable static mirror."""
    mirror_stack = npm_stack
    _sync(mirror_stack)
    _assert_ready_state(mirror_stack)

    destination = mirror_stack.publish_dir / PACKAGE_ID
    demo_v1 = destination / "demo/-/demo-1.0.0.tgz"
    dep_v1 = destination / "@test/dep/-/dep-1.0.0.tgz"
    assert demo_v1.is_file()
    assert dep_v1.is_file()
    metadata = json.loads((destination / "demo/index.json").read_text())
    assert metadata["versions"]["1.0.0"]["dist"]["tarball"] == (
        "https://mirror.test/npm/demo/-/demo-1.0.0.tgz"
    )
    _assert_cold_client_install()

    _assert_private_storage_is_not_served(mirror_stack)

    _set_fixture_state("v2")
    _sync(mirror_stack)
    demo_v2 = destination / "demo/-/demo-2.0.0.tgz"
    assert demo_v1.is_file()
    assert demo_v2.is_file()
    metadata = json.loads((destination / "demo/index.json").read_text())
    assert set(metadata["versions"]) == {"1.0.0", "2.0.0"}

    mirror_stack.docker_exec("rm", "/srv/publish/npm/demo/-/demo-2.0.0.tgz")
    assert not demo_v2.exists()
    _sync(mirror_stack)
    assert demo_v2.is_file()

    _set_fixture_state("unpublished")
    for _ in range(3):
        _sync(mirror_stack)
        if not demo_v1.exists():
            break
    assert not demo_v1.exists()
    assert demo_v2.is_file()
    metadata = json.loads((destination / "demo/index.json").read_text())
    assert set(metadata["versions"]) == {"2.0.0"}

    _set_fixture_state("removed")
    demo_index = destination / "demo/index.json"
    for _ in range(4):
        _sync(mirror_stack)
        if not demo_index.exists():
            break
    assert not demo_index.exists()
    assert not demo_v2.exists()
    assert not (destination / "demo").exists()
    assert dep_v1.is_file()

    # All internal state remains outside the directory Nginx maps to /npm/.
    assert not list(destination.rglob("*.part"))
    assert not list(destination.rglob("*checkpoint*"))


@pytest.mark.integration
def test_npm_manual_maintenance_repairs_without_advancing_state(npm_stack: Any) -> None:
    """Standalone verify and refresh repair data without changing daemon progress."""
    mirror_stack = npm_stack
    _set_fixture_state("v2")
    _sync(mirror_stack)
    _assert_ready_state(mirror_stack)

    destination = mirror_stack.publish_dir / PACKAGE_ID
    tarball = destination / "demo/-/demo-2.0.0.tgz"
    index = destination / "demo/index.json"
    original_tarball = tarball.read_bytes()
    original_progress = _npm_progress(mirror_stack)

    corrupt_script = (
        "from pathlib import Path; "
        "p=Path('/srv/publish/npm/demo/-/demo-2.0.0.tgz'); "
        "b=p.read_bytes(); p.write_bytes(b'X'*len(b))"
    )
    mirror_stack.docker_exec("python", "-c", corrupt_script)
    assert tarball.stat().st_size == len(original_tarball)
    assert tarball.read_bytes() != original_tarball

    _run_maintenance(mirror_stack, "verify")
    assert tarball.read_bytes() == original_tarball
    assert _npm_progress(mirror_stack) == original_progress

    remove_version_script = (
        "import json; from pathlib import Path; "
        "p=Path('/srv/publish/npm/demo/index.json'); "
        "d=json.loads(p.read_text()); d['versions'].pop('1.0.0'); "
        "p.write_text(json.dumps(d, separators=(',', ':')))"
    )
    mirror_stack.docker_exec("python", "-c", remove_version_script)
    assert set(json.loads(index.read_text())["versions"]) == {"2.0.0"}

    _run_maintenance(mirror_stack, "refresh")
    assert set(json.loads(index.read_text())["versions"]) == {"1.0.0", "2.0.0"}
    assert _npm_progress(mirror_stack) == original_progress
    _assert_private_storage_is_not_served(mirror_stack)

    # A public address change must rewrite unchanged indexes without refetching archives.
    inode = tarball.stat().st_ino
    config = json.loads(mirror_stack.docker_exec("cat", "/etc/mirror/config.json").stdout)
    config["hostname"] = "new.test"
    config["packages"][PACKAGE_ID]["href"] = "/mirrors/npm/"
    write_container_config("mirror", json.dumps(config))
    mirror_stack.docker_exec("mirror", "config", "reload")
    _sync(mirror_stack)
    dist = json.loads(index.read_text())["versions"]["2.0.0"]["dist"]
    assert dist["tarball"] == "https://new.test/mirrors/npm/demo/-/demo-2.0.0.tgz"
    assert tarball.stat().st_ino == inode


@contextmanager
def _hold_first_catalog_page(stack: Any) -> Iterator[dict]:
    """Pause the initial job after persistence of its starting sequence."""
    gate = "from pathlib import Path; root=Path('/srv/npm-state'); "
    run_fixture_python(FIXTURE_CONTAINER, gate + "(root/'waiting').unlink(missing_ok=True); (root/'pause').touch()")
    try:
        stack.trigger_sync(PACKAGE_ID)
        run_fixture_python(FIXTURE_CONTAINER, gate + """
import time
deadline = time.monotonic() + 15
while not (root / 'waiting').exists():
    assert time.monotonic() < deadline, 'worker did not reach the catalog'
    time.sleep(0.1)
""")
        yield _npm_progress(stack)
    finally:
        run_fixture_python(FIXTURE_CONTAINER, gate + "(root/'pause').unlink(missing_ok=True)")


@pytest.mark.integration
def test_npm_worker_loss_resumes_from_persisted_sequence(npm_stack: Any) -> None:
    """Losing a worker mid-page must retain the first registry sequence."""
    stack = npm_stack
    with _hold_first_catalog_page(stack) as initial:
        assert initial["initial_seq"] == 2
        stack.restart_process("worker")
        stack.wait_for_worker_ready()
    stack.wait_for_status(PACKAGE_ID, "ERROR", timeout=90)
    assert _npm_progress(stack)["last_key"] == ""
    _set_fixture_state("v2")
    _sync(stack)
    completed = _npm_progress(stack)
    assert completed["run_id"] != initial["run_id"]
    assert completed["initial_seq"] == 2
    assert completed["last_seq"] == 3 and completed["phase"] == "incremental"
    assert (stack.publish_dir / PACKAGE_ID / "demo/-/demo-2.0.0.tgz").is_file()


@pytest.mark.integration
def test_npm_master_restart_acknowledges_pending_batch(npm_stack: Any) -> None:
    """A private pending checkpoint survives a master restart and resumes the job."""
    stack = npm_stack
    previous = stack.package_lastsync(PACKAGE_ID)
    stopped = False
    try:
        with _hold_first_catalog_page(stack) as initial:
            progress = stack.worker_progress(PACKAGE_ID)
            assert "checkpoint" not in progress
            pid = progress["info"]["pid"]
            stack.stop_process("master")
            stopped = True
        snapshot = _wait_for_pending_checkpoint(stack, initial["run_id"])
        progress = stack.worker_progress(PACKAGE_ID)
        assert progress["syncing"] and progress["info"]["pid"] == pid
        assert "checkpoint" not in progress
        pending = snapshot["pending"]
        assert pending["run_id"] == initial["run_id"]
        assert pending["batch"] == initial["batch"] + 1
        assert pending["state"]["batch"] == pending["batch"]
        assert _npm_progress(stack) == initial
        assert snapshot["path"].startswith("/run/mirror-npm/")
        assert snapshot["path"].endswith("-" + initial["run_id"])
        assert snapshot["root"]["mode"] == 0o711
        assert snapshot["run"]["mode"] == 0o710
        assert snapshot["request"]["mode"] == 0o700
        assert snapshot["init"]["mode"] == 0o640
        assert snapshot["pending_file"]["mode"] == 0o600
        if snapshot["ack"] is not None:
            assert snapshot["ack"]["mode"] == 0o640
            assert snapshot["ack"]["uid"] == snapshot["run"]["uid"]
            assert snapshot["ack"]["gid"] == snapshot["run"]["gid"]
        assert snapshot["root"]["uid"] == snapshot["run"]["uid"]
        assert snapshot["run"]["uid"] == snapshot["init"]["uid"]
        assert snapshot["run"]["gid"] == snapshot["init"]["gid"]
        assert snapshot["request"]["uid"] == snapshot["pending_file"]["uid"]
        assert snapshot["request"]["gid"] == snapshot["pending_file"]["gid"]
    finally:
        if stopped:
            stack.start_process("master")
            stack.wait_for_master_ready()

    _wait_for_completion(stack, previous)
    completed = _npm_progress(stack)
    assert completed["run_id"] == initial["run_id"]
    assert completed["batch"] > pending["batch"]
    assert completed["phase"] == "incremental"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _checkpoint_snapshot(stack, initial["run_id"]) is not None:
        time.sleep(0.1)
    assert _checkpoint_snapshot(stack, initial["run_id"]) is None
