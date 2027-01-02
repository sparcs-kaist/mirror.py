"""Tests for sender-side ZFS replication primitives."""

import subprocess

import pytest

from mirror.downstream import zfs


def snapshot(name: str, guid: str, creation: int) -> zfs.Snapshot:
    """Build test snapshot metadata."""
    return zfs.Snapshot(name=name, dataset=name.split("@", 1)[0], guid=guid, creation=creation)


def record_snapshot(state: dict, value: zfs.Snapshot, **extra) -> None:
    """Record one managed snapshot in test state."""
    state.setdefault("snapshots", {})[value.guid] = {**value.to_dict(), "managed": True, **extra}


def snapshot_get_output(value: zfs.Snapshot) -> str:
    """Build output for ``zfs get guid,creation``."""
    return f"guid\t{value.guid}\ncreation\t{value.creation}\n"


def test_resolve_dataset_requires_exact_mountpoint(monkeypatch):
    monkeypatch.setattr(
        zfs,
        "run_zfs",
        lambda args: "pool/mirror\t/srv/mirror\tno\npool/debian\t/srv/mirror/debian\tyes\n",
    )

    assert zfs.resolve_dataset("/srv/mirror/debian/") == "pool/debian"
    with pytest.raises(zfs.ZfsConflictError):
        zfs.resolve_dataset("/srv/mirror/debian/dists")
    with pytest.raises(zfs.ZfsConflictError):
        zfs.resolve_dataset("/srv/mirror")


def test_create_snapshot_records_verified_guid(monkeypatch):
    calls = []

    def fake_run(arguments):
        calls.append(arguments)
        if arguments[0] == "get":
            return "guid\t101\ncreation\t1700000000\n"
        return ""

    monkeypatch.setattr(zfs, "run_zfs", fake_run)
    state = {}

    created = zfs.create_snapshot("pool/debian", "20260101T000000Z", state)

    assert created.guid == "101"
    assert state["snapshots"]["101"]["name"] == "pool/debian@mirrorpy-20260101T000000Z"
    assert calls[0] == ["snapshot", "pool/debian@mirrorpy-20260101T000000Z"]


def test_adopt_received_snapshot_verifies_unique_guid(monkeypatch):
    monkeypatch.setattr(
        zfs,
        "run_zfs",
        lambda args: "pool/debian@upstream-generation\t9001\t100\n",
    )
    state = {}

    adopted = zfs.adopt_received_snapshot("pool/debian", "9001", state)

    assert adopted.name == "pool/debian@upstream-generation"
    assert state["snapshots"]["9001"]["received"] is True


def test_protection_holds_target_and_snapshot_base(monkeypatch):
    target = snapshot("pool/debian@target", "2", 2)
    base = snapshot("pool/debian@base", "1", 1)
    state = {}
    record_snapshot(state, target)
    record_snapshot(state, base)
    calls = []
    active_holds = set()

    def fake_run(arguments):
        calls.append(arguments)
        if arguments[0] == "hold":
            active_holds.add((arguments[1], arguments[2]))
            return ""
        if arguments[0] == "holds":
            return "".join(
                f"{arguments[-1]}\t{tag}\t0\n"
                for tag, name in active_holds
                if name == arguments[-1]
            )
        if arguments[0] == "release":
            active_holds.remove((arguments[1], arguments[2]))
            return ""
        if arguments[0] == "get":
            name = arguments[-1]
            return snapshot_get_output(target if name == target.name else base)
        return ""

    monkeypatch.setattr(zfs, "run_zfs", fake_run)

    tag = zfs.protect_snapshot(target, "transfer:one", state, base_guid="1")

    assert ["hold", tag, target.name] in calls
    assert ["hold", tag, base.name] in calls
    assert state["jobs"]["transfer:one"]["base_name"] == base.name

    zfs.release_snapshot(target, "transfer:one", state)
    assert ["release", tag, base.name] in calls
    assert ["release", tag, target.name] in calls
    assert state["jobs"] == {}


def test_ensure_bookmark_shares_guid_across_routes(monkeypatch):
    value = snapshot("pool/debian@target", "42", 2)
    state = {}
    record_snapshot(state, value)
    calls = []

    def fake_run(arguments):
        calls.append(arguments)
        if arguments[:2] == ["get", "-H"] and arguments[-1] == value.name:
            return snapshot_get_output(value)
        if arguments[0] == "get":
            return "42\n"
        return ""

    monkeypatch.setattr(zfs, "run_zfs", fake_run)

    zfs.ensure_bookmark(value, "host-a:debian", state)
    zfs.ensure_bookmark(value, "host-b:debian", state)

    record = state["bookmarks"]["42"]
    assert record["references"] == ["host-a:debian", "host-b:debian"]
    assert ["bookmark", value.name, "pool/debian#mirrorpy-42"] in calls
    assert calls.count(["bookmark", value.name, "pool/debian#mirrorpy-42"]) == 1


def test_plan_full_incremental_noop_and_resume(monkeypatch):
    base = snapshot("pool/debian@base", "10", 1)
    target = snapshot("pool/debian@target", "20", 2)
    state = {}
    record_snapshot(state, base)
    record_snapshot(state, target)

    def fake_run(arguments):
        if arguments[-1] == base.name:
            return snapshot_get_output(base)
        return snapshot_get_output(target)

    monkeypatch.setattr(zfs, "run_zfs", fake_run)
    monkeypatch.setattr(zfs, "inspect_resume_token", lambda token: ("pool/debian", "10", "20"))

    full = zfs.plan_transfer("pool/debian", target, None, state)
    incremental = zfs.plan_transfer("pool/debian", target, "10", state)
    noop = zfs.plan_transfer("pool/debian", target, "20", state)
    resumed = zfs.plan_transfer(
        "pool/debian",
        target,
        "10",
        state,
        resume_token="1-abc",
        resume_base_guid="10",
        resume_target_guid="20",
    )

    assert zfs.build_send_command(full) == ["zfs", "send", target.name]
    assert zfs.build_send_command(incremental) == ["zfs", "send", "-i", base.name, target.name]
    assert zfs.build_send_command(noop) == []
    assert zfs.build_send_command(resumed) == ["zfs", "send", "-t", "1-abc"]


def test_resume_metadata_must_match_selected_transfer(monkeypatch):
    target = snapshot("pool/debian@target", "20", 2)
    state = {}
    record_snapshot(state, target)
    monkeypatch.setattr(zfs, "run_zfs", lambda args: snapshot_get_output(target))

    with pytest.raises(zfs.ZfsConflictError):
        zfs.plan_transfer(
            "pool/debian",
            target,
            "10",
            state,
            resume_token="1-abc",
            resume_base_guid="11",
            resume_target_guid="20",
        )


def test_incremental_plan_uses_bookmark_after_snapshot_cleanup(monkeypatch):
    target = snapshot("pool/debian@target", "20", 2)
    state = {
        "bookmarks": {
            "10": {
                "name": "pool/debian#mirrorpy-10",
                "dataset": "pool/debian",
                "guid": "10",
                "managed": True,
                "references": ["host-a:debian"],
            }
        }
    }
    record_snapshot(state, target)

    def fake_run(arguments):
        if arguments[-1] == target.name:
            return snapshot_get_output(target)
        return "10\n"

    monkeypatch.setattr(zfs, "run_zfs", fake_run)

    plan = zfs.plan_transfer("pool/debian", target, "10", state)

    assert plan.source == "pool/debian#mirrorpy-10"


def test_cleanup_keeps_newest_and_job_protected_snapshots(monkeypatch):
    values = [snapshot(f"pool/debian@s{number}", str(number), number) for number in range(1, 6)]
    state = {"jobs": {"job": {"target_guid": "1", "base_guid": None}}}
    for value in values:
        record_snapshot(state, value)
    calls = []

    def fake_run(arguments):
        calls.append(arguments)
        if arguments[0] == "list":
            return "".join(f"{value.name}\t{value.guid}\t{value.creation}\n" for value in values)
        if arguments[0] == "holds":
            return ""
        if arguments[1:5] == ["-H", "-o", "value", "clones"]:
            return "-\n"
        if arguments[1:5] == ["-H", "-p", "-o", "property,value"]:
            current = next(value for value in values if value.name == arguments[-1])
            return snapshot_get_output(current)
        return ""

    monkeypatch.setattr(zfs, "run_zfs", fake_run)

    deleted = zfs.cleanup_snapshots("pool/debian", 3, state)

    assert deleted == ["pool/debian@s2"]
    assert ["destroy", "pool/debian@s2"] in calls
    assert "1" in state["snapshots"]
    assert set(state["snapshots"]) == {"1", "3", "4", "5"}


def test_cleanup_skips_snapshot_with_external_hold(monkeypatch):
    old = snapshot("pool/debian@old", "1", 1)
    latest = snapshot("pool/debian@latest", "2", 2)
    state = {}
    record_snapshot(state, old)
    record_snapshot(state, latest)

    def fake_run(arguments):
        if arguments[0] == "list":
            return f"{old.name}\t1\t1\n{latest.name}\t2\t2\n"
        if arguments[0] == "holds":
            return f"{old.name}\toperator:keep\t0\n"
        raise AssertionError(f"unexpected command: {arguments}")

    monkeypatch.setattr(zfs, "run_zfs", fake_run)

    assert zfs.cleanup_snapshots("pool/debian", 1, state) == []


def test_cleanup_bookmark_waits_for_last_reference(monkeypatch):
    state = {
        "bookmarks": {
            "10": {
                "name": "pool/debian#mirrorpy-10",
                "dataset": "pool/debian",
                "guid": "10",
                "managed": True,
                "references": ["host-a:debian"],
            }
        }
    }
    calls = []
    monkeypatch.setattr(zfs, "run_zfs", lambda args: calls.append(args) or "10\n")

    assert zfs.cleanup_bookmarks("pool/debian", state) == []
    zfs.release_bookmark_reference("pool/debian", "10", "host-a:debian", state)
    assert zfs.cleanup_bookmarks("pool/debian", state) == ["pool/debian#mirrorpy-10"]
    assert ["destroy", "pool/debian#mirrorpy-10"] in calls


def test_run_zfs_raises_command_error(monkeypatch):
    result = subprocess.CompletedProcess(["zfs"], 1, "", "permission denied")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)

    with pytest.raises(zfs.ZfsCommandError) as error:
        zfs.run_zfs(["snapshot", "pool/debian@test"])

    assert error.value.returncode == 1
    assert "permission denied" in str(error.value)


def test_inspect_resume_token_decodes_actual_zfs_diagnostics(monkeypatch):
    diagnostic = """resume token contents:
        toname = pool/debian@target
        fromguid = 0xa
        toguid = 0x14
    """
    result = subprocess.CompletedProcess(["zfs"], 0, "", diagnostic)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)

    assert zfs.inspect_resume_token("1-opaque") == ("pool/debian", "10", "20")


def test_plan_rejects_resume_token_for_another_dataset(monkeypatch):
    target = snapshot("pool/debian@target", "20", 2)
    state = {}
    record_snapshot(state, target)
    monkeypatch.setattr(zfs, "run_zfs", lambda args: snapshot_get_output(target))
    monkeypatch.setattr(zfs, "inspect_resume_token", lambda token: ("pool/ubuntu", "10", "20"))

    with pytest.raises(zfs.ZfsConflictError):
        zfs.plan_transfer(
            "pool/debian",
            target,
            "10",
            state,
            resume_token="1-opaque",
            resume_base_guid="10",
            resume_target_guid="20",
        )


def test_create_snapshot_never_destroys_when_guid_lookup_fails(monkeypatch):
    calls = []

    def fake_run(arguments):
        calls.append(arguments)
        if arguments[0] == "get":
            raise zfs.ZfsCommandError(arguments, 1, "temporary error")
        return ""

    monkeypatch.setattr(zfs, "run_zfs", fake_run)
    state = {}

    with pytest.raises(zfs.ZfsCommandError):
        zfs.create_snapshot("pool/debian", "generation", state)

    assert not any(arguments[0] == "destroy" for arguments in calls)
    assert "pool/debian@mirrorpy-generation" in state["pending_snapshots"]


def test_dataset_rejects_option_like_name():
    with pytest.raises(ValueError):
        zfs.validate_dataset("-pool/debian")


@pytest.mark.parametrize("keep", [0, -1, True, "3"])
def test_cleanup_rejects_invalid_retention(keep):
    with pytest.raises(ValueError):
        zfs.cleanup_snapshots("pool/debian", keep, {})
