"""Opt-in integration tests for downstream ZFS replication primitives."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from mirror.downstream import zfs


pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class ZfsPair:
    """Two uniquely named child datasets reserved for one test."""

    source: str
    destination: str
    source_path: Path


def _run(arguments: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run one test-owned ZFS command without a shell."""
    return subprocess.run(
        arguments,
        stdin=kwargs.pop("stdin", subprocess.DEVNULL),
        capture_output=kwargs.pop("capture_output", True),
        check=kwargs.pop("check", True),
        timeout=60,
        **kwargs,
    )


def _exists(name: str) -> bool:
    return _run(
        ["zfs", "list", "-H", "-t", "filesystem,snapshot", "-o", "name", name],
        check=False,
    ).returncode == 0


def _destroy_exact_dataset(dataset: str) -> None:
    """Remove only an explicitly named test child and its direct objects."""
    if not _exists(dataset):
        return
    _run(["zfs", "receive", "-A", dataset], check=False)
    names: list[str] = []
    for object_type in ("snapshot", "bookmark"):
        listed = _run(
            ["zfs", "list", "-H", "-d", "1", "-t", object_type, "-o", "name", dataset],
            check=False,
        )
        names.extend(listed.stdout.decode().splitlines())
    for name in reversed(names):
        if name.startswith((dataset + "@", dataset + "#")):
            if "@" in name:
                holds = _run(["zfs", "holds", "-H", name], check=False)
                for line in holds.stdout.decode().splitlines():
                    fields = line.split("\t")
                    if len(fields) >= 2 and fields[1].startswith("mirrorpy:"):
                        _run(["zfs", "release", fields[1], name], check=False)
            _run(["zfs", "destroy", name], check=False)
    _run(["zfs", "destroy", dataset], check=True)


@pytest.fixture
def zfs_pair(tmp_path: Path) -> ZfsPair:
    """Create two new children under an explicitly authorized parent dataset."""
    parent = os.environ.get("MIRROR_TEST_ZFS_PARENT")
    if not parent:
        pytest.skip("set MIRROR_TEST_ZFS_PARENT to a disposable non-root parent dataset")
    if shutil.which("zfs") is None:
        pytest.skip("zfs command is unavailable")
    if "/" not in parent or parent.startswith(("/", "-")) or "@" in parent or "#" in parent:
        pytest.fail("MIRROR_TEST_ZFS_PARENT must name a non-root filesystem dataset")
    parent_info = _run(["zfs", "list", "-H", "-o", "name,type", parent], check=False)
    if parent_info.returncode != 0 or parent_info.stdout.decode().strip() != f"{parent}\tfilesystem":
        pytest.fail("MIRROR_TEST_ZFS_PARENT must already exist as a filesystem")

    suffix = uuid.uuid4().hex
    source = f"{parent}/mirrorpy-test-source-{suffix}"
    destination = f"{parent}/mirrorpy-test-destination-{suffix}"
    source_path = tmp_path / "source"
    if _exists(source) or _exists(destination):
        pytest.fail("generated ZFS test child already exists")
    _run(["zfs", "create", "-o", f"mountpoint={source_path}", source])
    pair = ZfsPair(source, destination, source_path)
    try:
        yield pair
    finally:
        _destroy_exact_dataset(destination)
        _destroy_exact_dataset(source)


def _pipe_send_receive(send: list[str], destination: str) -> None:
    """Pipe one send into a resumable, unmounted receive and check both exits."""
    sender = subprocess.Popen(send, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert sender.stdout is not None
    receive = ["zfs", "receive", "-s", "-u"]
    if not _exists(destination):
        receive.extend(["-o", "mountpoint=none", "-o", "canmount=off"])
    receive.append(destination)
    receiver = subprocess.run(
        receive,
        stdin=sender.stdout,
        capture_output=True,
        timeout=60,
        check=False,
    )
    sender.stdout.close()
    sender_stderr = sender.stderr.read() if sender.stderr is not None else b""
    sender_code = sender.wait(timeout=60)
    assert sender_code == 0, sender_stderr.decode("utf-8", "replace")
    assert receiver.returncode == 0, receiver.stderr.decode("utf-8", "replace")


def _guid(name: str) -> str:
    return _run(["zfs", "get", "-H", "-p", "-o", "value", "guid", name]).stdout.decode().strip()


def test_full_incremental_bookmark_hold_and_retention(zfs_pair: ZfsPair) -> None:
    state: dict = {}
    (zfs_pair.source_path / "payload").write_text("generation one\n")
    base = zfs.create_snapshot(zfs_pair.source, "base", state)
    _pipe_send_receive(zfs.build_send_command(zfs.plan_transfer(zfs_pair.source, base, None, state)), zfs_pair.destination)
    assert _guid(f"{zfs_pair.destination}@mirrorpy-base") == base.guid

    zfs.ensure_bookmark(base, "test-peer", state)
    (zfs_pair.source_path / "payload").write_text("generation two\n")
    target = zfs.create_snapshot(zfs_pair.source, "target", state)
    assert zfs.cleanup_snapshots(zfs_pair.source, 1, state) == [base.name]
    plan = zfs.plan_transfer(zfs_pair.source, target, base.guid, state)
    assert plan.source == f"{zfs_pair.source}#mirrorpy-{base.guid}"
    _pipe_send_receive(zfs.build_send_command(plan), zfs_pair.destination)
    assert _guid(f"{zfs_pair.destination}@mirrorpy-target") == target.guid

    protected = zfs.protect_snapshot(target, "retention-test", state)
    (zfs_pair.source_path / "payload").write_text("generation three\n")
    latest = zfs.create_snapshot(zfs_pair.source, "latest", state)
    _run(["zfs", "snapshot", f"{zfs_pair.source}@operator-owned"])
    assert zfs.cleanup_snapshots(zfs_pair.source, 1, state) == []
    assert protected in zfs.list_holds(target.name)
    zfs.release_snapshot(target, "retention-test", state)
    assert zfs.cleanup_snapshots(zfs_pair.source, 1, state) == [target.name]
    assert _exists(f"{zfs_pair.source}@operator-owned")
    assert _exists(latest.name)


def test_interrupted_incremental_resumes_from_real_token(zfs_pair: ZfsPair) -> None:
    state: dict = {}
    (zfs_pair.source_path / "base").write_bytes(b"base")
    base = zfs.create_snapshot(zfs_pair.source, "resume-base", state)
    _pipe_send_receive(zfs.build_send_command(zfs.plan_transfer(zfs_pair.source, base, None, state)), zfs_pair.destination)

    (zfs_pair.source_path / "large").write_bytes(os.urandom(16 * 1024 * 1024))
    target = zfs.create_snapshot(zfs_pair.source, "resume-target", state)
    incremental = zfs.plan_transfer(zfs_pair.source, target, base.guid, state)
    with tempfile.TemporaryFile() as stream:
        completed = subprocess.run(zfs.build_send_command(incremental), stdout=stream, stderr=subprocess.PIPE, check=False, timeout=60)
        assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
        size = stream.tell()
        assert size > 1024 * 1024
        stream.seek(0)
        interrupted = subprocess.run(
            ["zfs", "receive", "-s", "-u", zfs_pair.destination],
            input=stream.read(size // 2),
            capture_output=True,
            timeout=60,
            check=False,
        )
    assert interrupted.returncode != 0
    token = _run(
        ["zfs", "get", "-H", "-o", "value", "receive_resume_token", zfs_pair.destination]
    ).stdout.decode().strip()
    assert token not in {"", "-"}

    resumed = zfs.plan_transfer(
        zfs_pair.source,
        target,
        base.guid,
        state,
        resume_token=token,
        resume_base_guid=base.guid,
        resume_target_guid=target.guid,
    )
    _pipe_send_receive(zfs.build_send_command(resumed), zfs_pair.destination)
    assert _guid(f"{zfs_pair.destination}@mirrorpy-resume-target") == target.guid
