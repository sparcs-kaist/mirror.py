"""Config reload tests: hot-reload via CLI (``mirror config reload``) and SIGHUP.

mirror.py supports two reload trigger paths that share a single ``_perform_reload()``
implementation: the ``mirror config reload`` CLI subcommand (synchronous, returns the
result dict and exits non-zero on failure) and SIGHUP to the master PID (asynchronous,
result logged to mirror.log). Both paths are exercised here.
"""

import concurrent.futures
import json
import subprocess
import time
from contextlib import contextmanager
from copy import deepcopy

import pytest

from .helpers import (
    MirrorStack,
    clear_slow_rsync_gate,
    release_slow_rsync_gate,
    wait_for_slow_rsync_gate,
    write_container_config,
)


def _read_package_metadata(mirror_stack: MirrorStack) -> dict:
    """Read non-volatile package metadata from the master's status RPC.

    Args:
        mirror_stack(MirrorStack): Running integration stack.

    Returns:
        metadata(dict): Package IDs mapped to public configuration metadata.
    """
    script = (
        "import json; from mirror.socket.master import list_packages; "
        "print(json.dumps(list_packages()))"
    )
    result = mirror_stack.docker_exec("python3", "-c", script)
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    fields = {"id", "name", "href", "synctype", "syncrate", "link", "disabled"}
    return {
        pkg["id"]: {key: pkg[key] for key in fields}
        for pkg in payload["packages"]
    }


@pytest.mark.integration
def test_add_remove_package_via_master_restart(mirror_stack):
    """Editing config.json and restarting master registers the new package in stat.json.

    Steps:
    1. Read current config.json from inside the container.
    2. Add a new package 'rsync-extra' pointing at the same rsync-fixture.
    3. Write it back and restart master.
    4. Assert 'rsync-extra' appears in stat.json within 30s.
    5. Remove the package, restart master again, assert it disappears.
    """
    config = _read_config(mirror_stack)

    # Add rsync-extra package.
    config["packages"]["rsync-extra"] = {
        "name": "rsync-extra",
        "id": "rsync-extra",
        "href": "/rsync-extra",
        "synctype": "rsync",
        "syncrate": "PT30S",
        "link": [],
        "settings": {
            "hidden": False,
            "src": "rsync://rsync-fixture/data",
            "dst": "/srv/publish/rsync-extra",
            "options": {"username": "", "password": ""},
        },
    }

    _write_config(config)

    mirror_stack.restart_process("master")
    mirror_stack.wait_for_master_ready(timeout=30)

    # Poll stat.json for rsync-extra to appear.
    deadline = time.monotonic() + 30
    found = False
    while time.monotonic() < deadline:
        stat_result = mirror_stack.docker_exec(
            "cat", "/var/lib/mirror/stat.json",
        )
        if stat_result.returncode == 0:
            stat = json.loads(stat_result.stdout)
            if "rsync-extra" in stat.get("packages", {}):
                found = True
                break
        time.sleep(1)

    assert found, "rsync-extra did not appear in stat.json within 30s after master restart"

    # Remove rsync-extra and verify disappearance.
    del config["packages"]["rsync-extra"]
    _write_config(config)

    mirror_stack.restart_process("master")
    mirror_stack.wait_for_master_ready(timeout=30)

    deadline = time.monotonic() + 30
    removed = False
    while time.monotonic() < deadline:
        stat_result = mirror_stack.docker_exec(
            "cat", "/var/lib/mirror/stat.json",
        )
        if stat_result.returncode == 0:
            stat = json.loads(stat_result.stdout)
            if "rsync-extra" not in stat.get("packages", {}):
                removed = True
                break
        time.sleep(1)

    assert removed, "rsync-extra still present in stat.json 30s after removal + master restart"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_RSYNC_EXTRA_PKG = {
    "name": "rsync-extra",
    "id": "rsync-extra",
    "href": "/rsync-extra",
    "synctype": "rsync",
    "syncrate": "PT30S",
    "link": [],
    "settings": {
        "hidden": False,
        "src": "rsync://rsync-fixture/data",
        "dst": "/srv/publish/rsync-extra",
        "options": {"username": "", "password": ""},
    },
}

_RSYNC_SLOW_PKG = {
    "name": "rsync-slow",
    "id": "rsync-slow",
    "href": "/rsync-slow",
    "synctype": "rsync",
    "syncrate": "PT0S",
    "link": [],
    "settings": {
        "hidden": False,
        "src": "rsync://rsync-fixture/slow",
        "dst": "/srv/publish/rsync-slow",
        "options": {"username": "", "password": ""},
    },
}

_FTPSYNC_SLOW_PKG = {
    "name": "ftpsync-lifecycle",
    "id": "ftpsync-lifecycle",
    "href": "/ftpsync-lifecycle",
    "synctype": "ftpsync",
    "syncrate": "PT0S",
    "link": [],
    "settings": {
        "hidden": False,
        "src": "rsync-fixture",
        "dst": "/srv/publish/ftpsync-lifecycle",
        "options": {
            "email": "test@example.com",
            "hub": False,
            "path": "slow",
        },
    },
}

_GIT_WRAPPER = "/usr/local/bin/git"
_GIT_BACKUP = "/tmp/mirror-lifecycle-git.original"
_GIT_GATE_READY = "/tmp/mirror-lifecycle-git.ready"
_GIT_GATE_RELEASE = "/tmp/mirror-lifecycle-git.release"


def _write_config(config: dict) -> None:
    """Write a config dict to /etc/mirror/config.json inside the container via docker exec tee.

    Args:
        config(dict): Configuration dictionary to serialize and write.
    """
    write_container_config("mirror", json.dumps(config, indent=2))


def _read_config(mirror_stack) -> dict:
    """Read and parse /etc/mirror/config.json from the container.

    Args:
        mirror_stack: MirrorStack instance.

    Returns:
        config(dict): Parsed configuration dictionary.
    """
    result = mirror_stack.docker_exec("cat", "/etc/mirror/config.json")
    assert result.returncode == 0, f"Failed to read config.json: {result.stderr}"
    return json.loads(result.stdout)


def _cli_reload(mirror_stack) -> subprocess.CompletedProcess:
    """Run ``mirror config reload`` inside the container and return the result.

    Args:
        mirror_stack: MirrorStack instance.

    Returns:
        result(subprocess.CompletedProcess): Completed process with stdout, stderr, returncode.
    """
    return mirror_stack.docker_exec(
        "mirror", "config", "reload", check=False
    )


def _poll_stat_for_pkg(mirror_stack, pkgid: str, present: bool, timeout: float) -> bool:
    """Poll stat.json until pkgid is present (or absent) or timeout expires.

    Args:
        mirror_stack: MirrorStack instance.
        pkgid(str): Package identifier to check.
        present(bool): True to wait for presence, False to wait for absence.
        timeout(float): Maximum seconds to poll.

    Returns:
        matched(bool): True if the condition was satisfied within timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stat_result = mirror_stack.docker_exec("cat", "/var/lib/mirror/stat.json", check=False)
        if stat_result.returncode == 0:
            try:
                stat = json.loads(stat_result.stdout)
                found = pkgid in stat.get("packages", {})
                if found == present:
                    return True
            except json.JSONDecodeError:
                pass
        time.sleep(0.5)
    return False


def _read_master_log(mirror_stack) -> str:
    """Read the master daemon log from inside the container.

    Tries the time-based log path pattern. Falls back to journalctl output.

    Args:
        mirror_stack: MirrorStack instance.

    Returns:
        log_text(str): Combined log content, or empty string on failure.
    """
    # Try the structured log directory first (time-based folder).
    result = mirror_stack.docker_exec(
        "sh", "-c",
        "find /var/log/mirror -maxdepth 3 -name '*.log' ! -path '*/packages/*' "
        "| sort | xargs cat 2>/dev/null || true",
        check=False,
    )
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout

    # Fallback: read from journalctl for the mirror service.
    result = mirror_stack.docker_exec(
        "journalctl", "-u", "mirror.service", "--no-pager", "-n", "200", check=False
    )
    return result.stdout if result.returncode == 0 else ""


def _install_failing_git_wrapper(mirror_stack, *, gated: bool) -> None:
    """Replace git with a deterministic clone failure, optionally behind a gate."""
    if mirror_stack.docker_exec("test", "-e", _GIT_BACKUP, check=False).returncode == 0:
        mirror_stack.docker_exec("rm", "-f", _GIT_WRAPPER)
        mirror_stack.docker_exec("mv", _GIT_BACKUP, _GIT_WRAPPER)
    mirror_stack.docker_exec(
        "rm", "-f", _GIT_GATE_READY, _GIT_GATE_RELEASE
    )
    if mirror_stack.docker_exec("test", "-e", _GIT_WRAPPER, check=False).returncode == 0:
        mirror_stack.docker_exec("mv", _GIT_WRAPPER, _GIT_BACKUP)
    gate = ""
    if gated:
        gate = f"""
trap 'rm -f {_GIT_GATE_READY}' EXIT
touch {_GIT_GATE_READY}
remaining=300
while [ "$remaining" -gt 0 ] && [ ! -e {_GIT_GATE_RELEASE} ]; do
    sleep 0.1
    remaining=$((remaining - 1))
done
[ -e {_GIT_GATE_RELEASE} ] || exit 124
"""
    wrapper = f'#!/bin/sh\n[ "$1" = "clone" ] || exec /usr/bin/git "$@"\n{gate}\nexit 42\n'
    mirror_stack.write_file_in_fixture("mirror", _GIT_WRAPPER, wrapper.encode())
    mirror_stack.docker_exec("chmod", "0755", _GIT_WRAPPER)


def _restore_git_wrapper(mirror_stack) -> None:
    """Restore git after a lifecycle test and release a blocked clone first."""
    mirror_stack.docker_exec("touch", _GIT_GATE_RELEASE, check=False)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if mirror_stack.docker_exec(
            "test", "-e", _GIT_GATE_READY, check=False
        ).returncode != 0:
            break
        time.sleep(0.1)
    mirror_stack.docker_exec("rm", "-f", _GIT_WRAPPER)
    if mirror_stack.docker_exec("test", "-e", _GIT_BACKUP, check=False).returncode == 0:
        mirror_stack.docker_exec("mv", _GIT_BACKUP, _GIT_WRAPPER)
    mirror_stack.docker_exec(
        "rm", "-f", _GIT_GATE_READY, _GIT_GATE_RELEASE
    )


def _wait_for_path(mirror_stack, path: str, timeout: float = 10) -> None:
    """Wait until a path exists inside the mirror container."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if mirror_stack.docker_exec("test", "-e", path, check=False).returncode == 0:
            return
        time.sleep(0.1)
    raise TimeoutError(f"container path did not appear: {path}")


def _ftpsync_workdirs(mirror_stack, pkgid: str) -> list[str]:
    """List persistent ftpsync work directories for one package."""
    result = mirror_stack.docker_exec(
        "find",
        "/var/lib/mirror",
        "-maxdepth",
        "1",
        "-type",
        "d",
        "-name",
        f"mirror_ftpsync_{pkgid}-*",
        "-print",
    )
    return [line for line in result.stdout.splitlines() if line]


def _reload_result(mirror_stack) -> dict:
    """Request reload through the master RPC and return its complete result."""
    script = (
        "import json\n"
        "from pathlib import Path\n"
        "from mirror.socket.master import reload\n"
        "socket_path = Path('/var/run/mirror/master.sock.path').read_text().strip()\n"
        "print(json.dumps(reload(socket_path=socket_path)))\n"
    )
    result = mirror_stack.docker_exec("python3", "-c", script, check=False)
    assert result.returncode == 0, (
        f"reload RPC failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Hot-reload tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_add_package_via_cli_reload(mirror_stack):
    """Adding a package to config.json and running ``mirror config reload`` registers it.

    Steps:
    1. Read current config.json from the container.
    2. Add ``rsync-extra`` package.
    3. Write back and run ``mirror config reload``.
    4. Assert exit code 0 and stdout contains ``[OK] Reloaded`` and ``added=``.
    5. Poll stat.json (up to 5s) for ``rsync-extra``.
    6. Restore config.json and reload to clean up.
    """
    config = _read_config(mirror_stack)
    config["packages"]["rsync-extra"] = _RSYNC_EXTRA_PKG.copy()
    _write_config(config)

    try:
        result = _cli_reload(mirror_stack)
        assert result.returncode == 0, (
            f"mirror config reload exited {result.returncode}; stderr={result.stderr!r}"
        )
        assert "[OK] Reloaded" in result.stdout, (
            f"Expected '[OK] Reloaded' in stdout: {result.stdout!r}"
        )
        assert "added=" in result.stdout, (
            f"Expected 'added=' in stdout: {result.stdout!r}"
        )
        # The CLI prints lists using Python repr, so the exact form may be
        # added=['rsync-extra'] or added=["rsync-extra"]; both contain rsync-extra.
        assert "rsync-extra" in result.stdout, (
            f"Expected 'rsync-extra' in the added list in stdout: {result.stdout!r}"
        )

        found = _poll_stat_for_pkg(mirror_stack, "rsync-extra", present=True, timeout=5)
        assert found, "rsync-extra did not appear in stat.json within 5s after CLI reload"

    finally:
        # Restore: remove rsync-extra and reload.
        config_clean = _read_config(mirror_stack)
        config_clean["packages"].pop("rsync-extra", None)
        _write_config(config_clean)
        _cli_reload(mirror_stack)


@pytest.mark.integration
def test_add_package_via_sighup(mirror_stack):
    """Adding a package and sending SIGHUP to the master registers it.

    Steps:
    1. Add ``rsync-extra`` to config.json.
    2. Read master PID from /var/run/mirror/mirror.pid.
    3. Send SIGHUP via ``kill -HUP <pid>``.
    4. Poll stat.json (up to 10s) for ``rsync-extra``.
    5. Verify master log contains a ``Reload done`` line.
    6. Restore config.json and reload to clean up.
    """
    config = _read_config(mirror_stack)
    config["packages"]["rsync-extra"] = _RSYNC_EXTRA_PKG.copy()
    _write_config(config)

    try:
        # Get master PID.
        pid_result = mirror_stack.docker_exec("cat", "/var/run/mirror/mirror.pid")
        assert pid_result.returncode == 0, (
            f"Failed to read mirror.pid: {pid_result.stderr}"
        )
        master_pid = pid_result.stdout.strip()
        assert master_pid.isdigit(), f"Unexpected PID content: {master_pid!r}"

        # Send SIGHUP.
        kill_result = mirror_stack.docker_exec(
            "kill", "-HUP", master_pid, check=False
        )
        assert kill_result.returncode == 0, (
            f"kill -HUP {master_pid} failed: {kill_result.stderr}"
        )

        found = _poll_stat_for_pkg(mirror_stack, "rsync-extra", present=True, timeout=10)
        assert found, "rsync-extra did not appear in stat.json within 10s after SIGHUP"

        log_text = _read_master_log(mirror_stack)
        assert "Reload done" in log_text, (
            f"Expected 'Reload done' in master log after SIGHUP; log tail:\n{log_text[-2000:]}"
        )

    finally:
        config_clean = _read_config(mirror_stack)
        config_clean["packages"].pop("rsync-extra", None)
        _write_config(config_clean)
        _cli_reload(mirror_stack)


@pytest.mark.integration
def test_remove_idle_package_via_cli(mirror_stack):
    """Removing an idle package and reloading drops it from stat.json.

    Steps:
    1. Add ``rsync-extra`` and reload so it appears in stat.json.
    2. Remove ``rsync-extra`` from config.json.
    3. Run ``mirror config reload``; assert ``removed=`` in stdout.
    4. Assert stat.json no longer contains ``rsync-extra``.
    """
    # Add rsync-extra first.
    config = _read_config(mirror_stack)
    config["packages"]["rsync-extra"] = _RSYNC_EXTRA_PKG.copy()
    _write_config(config)
    add_result = _cli_reload(mirror_stack)
    assert add_result.returncode == 0, (
        f"Setup reload (add) failed: {add_result.stderr!r}"
    )
    # Confirm it's present.
    found = _poll_stat_for_pkg(mirror_stack, "rsync-extra", present=True, timeout=5)
    assert found, "rsync-extra not in stat.json after add reload (test setup failed)"

    # Wait until rsync-extra is not actively syncing before removing it.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        status = mirror_stack.package_status("rsync-extra")
        if status != "SYNC":
            break
        time.sleep(0.5)

    # Remove rsync-extra.
    config = _read_config(mirror_stack)
    config["packages"].pop("rsync-extra", None)
    _write_config(config)

    result = _cli_reload(mirror_stack)
    assert result.returncode == 0, (
        f"mirror config reload (remove) exited {result.returncode}; stderr={result.stderr!r}"
    )
    assert "removed=" in result.stdout, (
        f"Expected 'removed=' in stdout: {result.stdout!r}"
    )
    assert "rsync-extra" in result.stdout, (
        f"Expected 'rsync-extra' in the removed list in stdout: {result.stdout!r}"
    )

    gone = _poll_stat_for_pkg(mirror_stack, "rsync-extra", present=False, timeout=5)
    assert gone, "rsync-extra still in stat.json 5s after remove reload"


@pytest.mark.integration
def test_path_setting_warn_and_ignore(mirror_stack):
    """Changing non-hot-reloadable settings warns but does not apply them.

    Steps:
    1. Edit config.json to change ``socket_path`` and ``logfolder`` to dummy values.
    2. Run ``mirror config reload``; assert exit 0.
    3. Assert stdout contains ``[WARN]`` for each changed field.
    4. Assert the daemon is still reachable on the original socket by running
       ``mirror config reload`` again successfully.
    5. Restore config.json.
    """
    config = _read_config(mirror_stack)
    settings = config.get("settings", {})
    had_socket_path = "socket_path" in settings
    original_socket_path = settings.get("socket_path")
    original_logfolder = settings.get("logfolder", "/var/log/mirror")

    config["settings"]["socket_path"] = "/tmp/fake-mirror-socket"
    config["settings"]["logfolder"] = "/tmp/fake-log"
    _write_config(config)

    try:
        result = _cli_reload(mirror_stack)
        assert result.returncode == 0, (
            f"mirror config reload exited {result.returncode} with path changes; "
            f"stderr={result.stderr!r}"
        )
        assert "[WARN]" in result.stdout, (
            f"Expected '[WARN]' in stdout for non-hot-reloadable setting changes: {result.stdout!r}"
        )
        # At least one of the two changed settings should be mentioned.
        assert "socket_path" in result.stdout or "logfolder" in result.stdout, (
            f"Expected mention of socket_path or logfolder in stdout: {result.stdout!r}"
        )

        # Prove the daemon is still listening on the original socket.
        second_result = _cli_reload(mirror_stack)
        assert second_result.returncode == 0, (
            "Daemon unreachable after path-setting warn-and-ignore reload; "
            f"stderr={second_result.stderr!r}"
        )

    finally:
        if had_socket_path:
            config["settings"]["socket_path"] = original_socket_path
        else:
            config["settings"].pop("socket_path", None)
        config["settings"]["logfolder"] = original_logfolder
        _write_config(config)
        _cli_reload(mirror_stack)


@pytest.mark.integration
def test_malformed_config_no_state_change(mirror_stack):
    """Malformed config reload preserves package membership and public metadata.

    Steps:
    1. Snapshot stat package IDs and runtime RPC metadata.
    2. Write garbage JSON to config.json.
    3. Run ``mirror config reload``; assert exit 1.
    4. Assert package IDs and metadata are unchanged despite background syncs.
    5. Restore original config and confirm a subsequent reload exits 0.
    """
    # Snapshot stat.json.
    stat_before = mirror_stack.docker_exec("cat", "/var/lib/mirror/stat.json")
    assert stat_before.returncode == 0, "Failed to read stat.json before test"
    stat_snapshot = json.loads(stat_before.stdout)
    metadata_snapshot = _read_package_metadata(mirror_stack)
    assert metadata_snapshot, "Expected baseline packages for the reload regression check"

    # Snapshot original config for restoration.
    original_config = _read_config(mirror_stack)

    # Write malformed config.
    write_container_config("mirror", "not valid json {{{")

    try:
        result = _cli_reload(mirror_stack)
        assert result.returncode != 0, (
            f"Expected non-zero exit from reload with malformed config; got 0. "
            f"stdout={result.stdout!r}"
        )

        stat_after = mirror_stack.docker_exec("cat", "/var/lib/mirror/stat.json", check=False)
        assert stat_after.returncode == 0, (
            "stat.json became unreadable after malformed-config reload: "
            f"stderr={stat_after.stderr!r}"
        )
        saved = json.loads(stat_after.stdout)
        assert saved["mirrorname"] == stat_snapshot["mirrorname"]
        assert set(saved["packages"]) == set(stat_snapshot["packages"])
        assert _read_package_metadata(mirror_stack) == metadata_snapshot

    finally:
        # Restore original config and verify daemon is still functional.
        _write_config(original_config)
        recovery = _cli_reload(mirror_stack)
        assert recovery.returncode == 0, (
            f"Recovery reload after malformed config failed; stderr={recovery.stderr!r}"
        )


@pytest.mark.integration
def test_concurrent_cli_reloads(mirror_stack):
    """Concurrent reloads apply one real package addition consistently.

    Writes a new package before spawning three reload clients. All requests
    must succeed, at least one must report the addition, and the final runtime
    metadata must contain the complete requested package definition.
    """
    original_config = _read_config(mirror_stack)
    changed_config = deepcopy(original_config)
    changed_config["packages"]["rsync-extra"] = _RSYNC_EXTRA_PKG.copy()
    _write_config(changed_config)

    def _run_reload() -> subprocess.CompletedProcess:
        return subprocess.run(
            ["docker", "exec", "mirror", "mirror", "config", "reload"],
            capture_output=True,
            text=True,
            check=False,
        )

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(_run_reload) for _ in range(3)]
            results = [f.result() for f in concurrent.futures.as_completed(futures)]

        for i, res in enumerate(results):
            assert res.returncode == 0, (
                f"Concurrent reload #{i} exited {res.returncode}; stderr={res.stderr!r}"
            )
            assert "[OK] Reloaded" in res.stdout, (
                f"Concurrent reload #{i} stdout missing '[OK] Reloaded': {res.stdout!r}"
            )

        assert any("rsync-extra" in result.stdout for result in results), (
            "No concurrent reload reported the package addition"
        )
        expected = _RSYNC_EXTRA_PKG
        metadata = _read_package_metadata(mirror_stack)["rsync-extra"]
        assert metadata == {
            "id": expected["id"],
            "name": expected["name"],
            "href": expected["href"],
            "synctype": expected["synctype"],
            "syncrate": expected["syncrate"],
            "link": expected["link"],
            "disabled": False,
        }
        assert _poll_stat_for_pkg(
            mirror_stack, "rsync-extra", present=True, timeout=5
        )
    finally:
        _write_config(original_config)
        recovery = _cli_reload(mirror_stack)
        assert recovery.returncode == 0, (
            "Failed to restore config after concurrent reload test: "
            f"stderr={recovery.stderr!r}"
        )


@pytest.mark.integration
def test_in_flight_package_killed_on_remove(mirror_stack):
    """Removing a package while its sync is in-flight kills the subprocess.

    The fixture's pre-transfer hook publishes a readiness file and waits for a
    release file for at most 60 seconds. This makes the remove reload race-free
    while still bounding a failed test's lifetime.
    """
    pkgid = "rsync-slow"
    original_config = _read_config(mirror_stack)
    clear_slow_rsync_gate()

    try:
        config = _read_config(mirror_stack)
        config["packages"][pkgid] = _RSYNC_SLOW_PKG.copy()
        _write_config(config)
        add_result = _reload_result(mirror_stack)
        assert add_result["status"] == "ok"
        assert pkgid in add_result["added"]

        mirror_stack.trigger_sync(pkgid)
        wait_for_slow_rsync_gate()

        progress = mirror_stack.worker_progress(pkgid)
        assert progress["syncing"] is True
        worker_pid = progress["info"]["pid"]
        assert isinstance(worker_pid, int) and worker_pid > 0
        assert mirror_stack.docker_exec(
            "kill", "-0", str(worker_pid), check=False
        ).returncode == 0

        config = _read_config(mirror_stack)
        config["packages"].pop(pkgid)
        _write_config(config)
        remove_result = _reload_result(mirror_stack)

        assert remove_result["status"] == "ok"
        assert pkgid in remove_result["removed"]
        assert pkgid in remove_result["killed_inflight"]
        assert pkgid not in remove_result["killed_timeout"]
        assert _poll_stat_for_pkg(mirror_stack, pkgid, present=False, timeout=5)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if mirror_stack.docker_exec(
                "kill", "-0", str(worker_pid), check=False
            ).returncode != 0:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"worker process {worker_pid} survived package removal")

        responsive = _cli_reload(mirror_stack)
        assert responsive.returncode == 0, (
            "master stopped responding after in-flight package removal: "
            f"stderr={responsive.stderr!r}"
        )
    finally:
        release_slow_rsync_gate()
        mirror_stack.docker_exec(
            "python3",
            "-c",
            "from mirror.socket.worker import stop_command; "
            "stop_command(job_id='rsync-slow')",
            check=False,
        )
        _write_config(original_config)
        _cli_reload(mirror_stack)


@contextmanager
def _running_ftpsync(mirror_stack, pkgid: str, *, pause_clone: bool):
    """Start a manual ftpsync and keep its rsync transfer blocked until released."""
    original_config = _read_config(mirror_stack)
    package = deepcopy(_FTPSYNC_SLOW_PKG)
    package.update({"id": pkgid, "name": pkgid, "href": f"/{pkgid}"})
    package["settings"]["dst"] = f"/srv/publish/{pkgid}"
    clear_slow_rsync_gate()
    try:
        _install_failing_git_wrapper(mirror_stack, gated=pause_clone)
        config = deepcopy(original_config)
        config["packages"][pkgid] = package
        _write_config(config)
        add_result = _reload_result(mirror_stack)
        assert add_result["status"] == "ok"
        assert pkgid in add_result["added"]

        mirror_stack.trigger_sync(pkgid)
        yield
    finally:
        mirror_stack.docker_exec("touch", _GIT_GATE_RELEASE, check=False)
        mirror_stack.docker_exec(
            "python3",
            "-c",
            "from mirror.socket.worker import stop_command; "
            f"stop_command(job_id={pkgid!r})",
            check=False,
        )
        release_slow_rsync_gate()
        _restore_git_wrapper(mirror_stack)
        _write_config(original_config)
        restored = _cli_reload(mirror_stack)
        assert restored.returncode == 0, restored.stderr


@pytest.mark.integration
def test_preparing_removal_survives_delegation_and_master_restart(mirror_stack):
    """A removal during preparation stays tracked through worker completion.

    The git wrapper holds ftpsync before worker delegation. Reload removes the
    package while preparation is active, then the rsync fixture gate holds the
    delegated subprocess while the master restarts. Completion must remove the
    deferred package and its persistent ftpsync work directory.
    """
    pkgid = "ftpsync-preparing-remove"
    with _running_ftpsync(mirror_stack, pkgid, pause_clone=True):
        _wait_for_path(mirror_stack, _GIT_GATE_READY)
        assert mirror_stack.package_status(pkgid) == "SYNC"
        assert mirror_stack.worker_progress(pkgid)["syncing"] is False
        assert _ftpsync_workdirs(mirror_stack, pkgid)

        config = _read_config(mirror_stack)
        config["packages"].pop(pkgid)
        _write_config(config)
        remove_result = _reload_result(mirror_stack)

        assert remove_result["status"] == "ok"
        assert pkgid in remove_result["removed"]
        assert pkgid not in remove_result["killed_inflight"]
        assert any(
            pkgid in warning and "deferred" in warning
            for warning in remove_result["warnings"]
        )
        assert mirror_stack.package_status(pkgid) == "SYNC"

        mirror_stack.docker_exec("touch", _GIT_GATE_RELEASE)
        wait_for_slow_rsync_gate(timeout=30)
        progress_before = mirror_stack.worker_progress(pkgid)
        assert progress_before["syncing"] is True
        worker_pid = progress_before["info"]["pid"]

        mirror_stack.restart_process("master")
        mirror_stack.wait_for_master_ready(timeout=30)

        progress_after = mirror_stack.worker_progress(pkgid)
        assert isinstance(worker_pid, int) and worker_pid > 0
        assert progress_after["syncing"] is True
        assert progress_after["info"]["pid"] == worker_pid
        assert mirror_stack.package_status(pkgid) == "SYNC"

        # Keep the release marker present for every rsync phase run by ftpsync.
        mirror_stack.write_file_in_fixture("rsync-fixture", "/tmp/mirror-slow-rsync.release", b"")
        assert _poll_stat_for_pkg(mirror_stack, pkgid, present=False, timeout=30)
        assert not mirror_stack.worker_progress(pkgid)["syncing"]
        assert not _ftpsync_workdirs(mirror_stack, pkgid)


@pytest.mark.integration
def test_ftpsync_completion_uses_original_hook_after_rsync_reload(mirror_stack):
    """Changing ftpsync to rsync mid-run still cleans the ftpsync workdir."""
    pkgid = "ftpsync-switch"
    with _running_ftpsync(mirror_stack, pkgid, pause_clone=False):
        wait_for_slow_rsync_gate(timeout=30)
        assert mirror_stack.worker_progress(pkgid)["syncing"] is True
        workdirs = _ftpsync_workdirs(mirror_stack, pkgid)
        assert workdirs

        replacement = deepcopy(_RSYNC_EXTRA_PKG)
        replacement.update({"id": pkgid, "name": pkgid, "href": f"/{pkgid}"})
        replacement["syncrate"] = "PT0S"
        replacement["settings"]["dst"] = f"/srv/publish/{pkgid}"
        config = _read_config(mirror_stack)
        config["packages"][pkgid] = replacement
        _write_config(config)
        change_result = _reload_result(mirror_stack)

        assert change_result["status"] == "ok"
        assert pkgid in change_result["modified"]
        assert any(
            pkgid in warning and "synctype change" in warning
            for warning in change_result["warnings"]
        )
        assert mirror_stack.runtime_package(pkgid)["synctype"] == "ftpsync"

        mirror_stack.write_file_in_fixture("rsync-fixture", "/tmp/mirror-slow-rsync.release", b"")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            runtime = mirror_stack.runtime_package(pkgid)
            if runtime["synctype"] == "rsync" and runtime["status"]["status"] != "SYNC":
                break
            time.sleep(0.2)
        else:
            pytest.fail("deferred rsync configuration was not applied after completion")

        assert runtime["status"]["status"] == "ACTIVE", runtime
        assert not _ftpsync_workdirs(mirror_stack, pkgid), (
            "The original ftpsync completion hook did not remove workdirs: "
            f"{workdirs}"
        )
