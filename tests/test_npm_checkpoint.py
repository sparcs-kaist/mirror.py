"""npm-owned checkpoint file transport."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import asdict
from pathlib import Path

import pytest

from mirror.sync import _npm_checkpoint as checkpoint
from mirror.sync._npm_state import Progress, Settings


@pytest.fixture
def channel_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "mirror-npm"
    monkeypatch.setattr(checkpoint, "ROOT", root)
    return root


def _state() -> dict:
    settings = Settings.parse(
        "https://registry.npmjs.org",
        "/srv/npm",
        "mirror.test",
        "/npm",
        {},
    )
    return asdict(Progress.start(settings, None))


def _wait_pending(path: Path) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if (path / "request" / "pending.json").exists():
            return
        time.sleep(0.01)
    raise AssertionError("checkpoint request was not published")


def test_round_trip_persists_only_after_matching_ack(channel_root: Path) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    path = checkpoint.create("npm", state, uid, gid)
    assert path == checkpoint.run_path("npm", state["run_id"])
    assert channel_root.stat().st_mode & 0o777 == 0o711
    assert path.stat().st_mode & 0o777 == 0o710
    assert (path / "request").stat().st_mode & 0o777 == 0o700
    assert (path / "init.json").stat().st_mode & 0o777 == 0o640

    result: list[object] = []

    def save() -> None:
        try:
            with checkpoint.CheckpointClient(path) as client:
                changed = state.copy()
                changed["copied"] = 10
                client.save(changed)
                result.append(client.state)
        except Exception as exc:
            result.append(exc)

    thread = threading.Thread(target=save)
    thread.start()
    _wait_pending(path)
    pending = checkpoint.read_pending(path, uid, gid)
    assert pending is not None
    assert pending["batch"] == pending["state"]["batch"] == 1
    assert pending["state"]["copied"] == 10
    assert thread.is_alive()
    checkpoint.acknowledge(path, state["run_id"], 1, True, gid)
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert not isinstance(result[0], Exception)
    assert result[0]["batch"] == 1
    assert checkpoint.read_pending(path, uid, gid) is None
    checkpoint.cleanup(path)
    assert not path.exists()


def test_stale_ack_is_ignored_and_future_ack_is_rejected(channel_root: Path) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    path = checkpoint.create("npm", state, uid, gid)

    with checkpoint.CheckpointClient(path) as client:
        first: list[Exception] = []
        thread = threading.Thread(target=lambda: _capture_save(client, state, first))
        thread.start()
        _wait_pending(path)
        checkpoint.acknowledge(path, state["run_id"], 1, True, gid)
        thread.join(timeout=3)
        assert not first and client.state["batch"] == 1

        second: list[Exception] = []
        thread = threading.Thread(target=lambda: _capture_save(client, state, second))
        thread.start()
        _wait_pending(path)
        time.sleep(0.1)
        assert thread.is_alive()
        checkpoint.acknowledge(path, state["run_id"], 2, True, gid)
        thread.join(timeout=3)
        assert not second and client.state["batch"] == 2

        checkpoint.acknowledge(path, state["run_id"], 4, True, gid)
        with pytest.raises(ValueError, match="ahead"):
            client.save(state)


def _capture_save(client: checkpoint.CheckpointClient, state: dict, errors: list[Exception]) -> None:
    try:
        client.save(state)
    except Exception as exc:
        errors.append(exc)


def test_rejection_does_not_advance_or_remove_pending(channel_root: Path) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    path = checkpoint.create("npm", state, uid, gid)
    errors: list[Exception] = []
    with checkpoint.CheckpointClient(path) as client:
        thread = threading.Thread(target=lambda: _capture_save(client, state, errors))
        thread.start()
        _wait_pending(path)
        checkpoint.acknowledge(path, state["run_id"], 1, False, gid)
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert len(errors) == 1 and "rejected" in str(errors[0])
        assert client.state["batch"] == 0
        assert (path / "request" / "pending.json").is_file()


def test_missing_pending_is_cheap_but_invalid_layout_fails(
    channel_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    path = checkpoint.create("npm", state, uid, gid)
    real_read = checkpoint._read_json

    def fail_init(candidate: Path, **kwargs):
        if candidate.name == "init.json":
            raise AssertionError("idle polling must not read initial state")
        return real_read(candidate, **kwargs)

    monkeypatch.setattr(checkpoint, "_read_json", fail_init)
    assert checkpoint.read_pending(path, uid, gid) is None
    (path / "request").chmod(0o755)
    with pytest.raises(OSError, match="unsafe permissions"):
        checkpoint.read_pending(path, uid, gid)


def test_unsafe_root_and_existing_run_are_never_replaced(channel_root: Path) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    channel_root.mkdir(mode=0o755)
    with pytest.raises(OSError, match="unsafe permissions"):
        checkpoint.create("npm", state, uid, gid)
    channel_root.chmod(0o711)
    path = checkpoint.run_path("npm", state["run_id"])
    path.mkdir(mode=0o700)
    marker = path / "keep"
    marker.write_text("owned by an existing run")
    with pytest.raises(FileExistsError):
        checkpoint.create("npm", state, uid, gid)
    assert marker.read_text() == "owned by an existing run"


def test_create_enforces_root_mode_under_restrictive_umask(channel_root: Path) -> None:
    previous = os.umask(0o077)
    try:
        checkpoint.create("npm", _state(), os.geteuid(), os.getegid())
    finally:
        os.umask(previous)
    assert channel_root.stat().st_mode & 0o777 == 0o711


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "bad-mode", "oversized"])
def test_untrusted_pending_file_is_rejected(channel_root: Path, tmp_path: Path, kind: str) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    path = checkpoint.create("npm", state, uid, gid)
    pending = path / "request" / "pending.json"
    source = tmp_path / "source"
    source.write_text("{}")
    if kind == "symlink":
        pending.symlink_to(source)
    elif kind == "hardlink":
        os.link(source, pending)
    elif kind == "bad-mode":
        pending.write_text("{}")
        pending.chmod(0o644)
    else:
        pending.write_bytes(b"x" * (checkpoint.MAX_MESSAGE_SIZE + 1))
        pending.chmod(0o600)
    with pytest.raises((OSError, ValueError)):
        checkpoint.read_pending(path, uid, gid)


def test_disappearing_channel_wakes_waiting_child(channel_root: Path) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    path = checkpoint.create("npm", state, uid, gid)
    errors: list[Exception] = []
    with checkpoint.CheckpointClient(path) as client:
        thread = threading.Thread(target=lambda: _capture_save(client, state, errors))
        thread.start()
        _wait_pending(path)
        checkpoint.cleanup(path)
        thread.join(timeout=3)
    assert len(errors) == 1 and "disappeared" in str(errors[0])


def test_paths_and_full_progress_are_strictly_validated(channel_root: Path) -> None:
    state = _state()
    uid, gid = os.geteuid(), os.getegid()
    with pytest.raises(ValueError):
        checkpoint.run_path("npm", "../bad")
    with pytest.raises(ValueError):
        checkpoint.create("npm", {"run_id": state["run_id"]}, uid, gid)
    with pytest.raises(ValueError):
        checkpoint.read_pending(channel_root.parent / "outside", uid, gid)

    path = checkpoint.create("npm", state, uid, gid)
    changed = state.copy()
    changed["run_id"] = "0" * 32
    with checkpoint.CheckpointClient(path) as client:
        with pytest.raises(ValueError, match="different run"):
            client.save(changed)
