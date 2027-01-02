"""Advance one pinned generation at a time for each ZFS subscription."""

import sys
import time
import uuid
from pathlib import Path

import mirror
from mirror.downstream import zfs
from mirror.downstream.routes import Route
from mirror.structure import Package

Action = tuple[str, list[list[str]]]


def prepare_generation(package: Package, state: dict) -> None:
    """Capture once per completed update while the master excludes new writers."""
    revision = state.get("revision")
    if not revision or state.get("generation") == revision or package.status != "ACTIVE":
        return
    dataset = zfs.resolve_dataset(package.settings.dst)
    if state.get("dataset", dataset) != dataset:
        raise zfs.ZfsConflictError("package dataset changed")
    if state.get("pending_snapshots"):
        raise zfs.ZfsConflictError("unverified snapshot requires reconciliation")
    snapshot = zfs.create_snapshot(dataset, uuid.uuid4().hex, state)
    root = Path(package.settings.dst) / ".zfs" / "snapshot" / snapshot.name.split("@", 1)[1]
    state.update(dataset=dataset, generation=revision, latest=snapshot.guid, root=str(root), cleanup=True)


def pin_target(state: dict, target: dict) -> zfs.Snapshot:
    """Hold the target independently of other peers and concurrent source updates."""
    if not target.get("transfer"):
        snapshot = zfs.Snapshot.from_dict(state["snapshots"][state["latest"]])
        transfer = uuid.uuid4().hex
        zfs.protect_snapshot(snapshot, transfer, state)
        target.update(transfer=transfer, guid=snapshot.guid, revision=state["generation"], root=state["root"])
    return zfs.Snapshot.from_dict(state["snapshots"][target["guid"]])


def stream_action(peer: dict, state: dict, target: dict, snapshot: zfs.Snapshot, remote: list[str]) -> Action:
    """Require a real common base, an empty destination or a matching interrupted receive."""
    snapshots = peer.get("snapshots", [])
    base = zfs.validate_guid(snapshots[-1]["guid"]) if snapshots else None
    token = peer.get("resume_token")
    if token:
        reservation = peer.get("publication", {})
        if reservation.get("transfer_id") != target["transfer"] or reservation.get("target_guid") != snapshot.guid:
            raise zfs.ZfsConflictError("different transfer is reserved")
        if "base" not in target or target["base"] != base:
            raise zfs.ZfsConflictError("unexpected partial receive")
    elif base is None:
        if peer.get("status") != "not_initialized" or target.get("base") is not None:
            raise zfs.ZfsConflictError("destination is not empty")
    elif peer.get("status") != "ready":
        raise zfs.ZfsConflictError("receiver unavailable")
    plan = zfs.plan_transfer(snapshot.dataset, snapshot, base, state, token, target.get("base"), snapshot.guid)
    if plan.kind == "full":
        available = peer.get("available")
        if available is not None:
            estimate = zfs.run_zfs(["send", "-nP", snapshot.name])
            for line in estimate.splitlines():
                if line.startswith("size\t") and int(line.split()[1]) > int(available):
                    raise zfs.ZfsConflictError("insufficient receiver space")
        target["bootstrap"] = True
    if "base" in target and target["base"] != base:
        raise zfs.ZfsConflictError("base changed during transfer")
    target["base"] = base
    state["jobs"][target["transfer"]]["base_guid"] = base
    if plan.source and "@" in plan.source and not target.get("base_hold"):
        source = zfs.Snapshot.from_dict(state["snapshots"][base])
        hold = uuid.uuid4().hex
        zfs.protect_snapshot(source, hold, state)
        target["base_hold"] = hold
    return "zfs_receive", [zfs.build_send_command(plan), remote]


def catch_up(state: dict, target: dict) -> bool:
    """Select the newest generation once after the initial stream completes."""
    if not target.get("bootstrap") or state["latest"] == target["guid"]:
        return False
    previous = target["transfer"]
    newer = {}
    pin_target(state, newer)
    target.update(newer, base=target["guid"], base_hold=previous, bootstrap=False)
    return True


def confirm(state: dict, target: dict, host: str, snapshot: zfs.Snapshot) -> None:
    """Keep the old reference and holds until the new bookmark is checkpointed."""
    zfs.ensure_bookmark(snapshot, host, state)
    target.update(confirmed=target["revision"], confirmed_guid=snapshot.guid, confirmed_at=time.time(),
                  stage="release", failures=0)


def release_confirmed(state: dict, target: dict, host: str) -> None:
    """Drop job references after durable confirmation, then schedule cleanup."""
    for guid, record in state.get("bookmarks", {}).items():
        if guid != target["confirmed_guid"] and host in record["references"]:
            zfs.release_bookmark_reference(record["dataset"], guid, host, state)
    release_pins(state, target)
    target["stage"] = "done"
    state["cleanup"] = True


def release_pins(state: dict, target: dict) -> None:
    """Release an individual transfer's holds only after its processes exit."""
    for key in ("base_hold", "transfer"):
        job = target.get(key)
        if job and job in state["jobs"]:
            guid = state["jobs"][job]["target_guid"]
            zfs.release_snapshot(zfs.Snapshot.from_dict(state["snapshots"][guid]), job, state)
        target.pop(key, None)
    for key in ("base", "root", "revision", "guid", "bootstrap"):
        target.pop(key, None)


def advance(package: Package, route: Route, target: dict, response: dict | None) -> Action | None:
    """Plan the next worker pipeline without persisting a resume token."""
    state = package.statusinfo.delivery
    snapshot = pin_target(state, target)
    stage = target.get("stage")
    fields = dict(method=route.method, transfer_id=target["transfer"], target_guid=snapshot.guid)

    def remote(op: str) -> list[str]:
        return route.command(package.pkgid, op, **fields)

    if response is None:
        return "hello", [remote("hello")]
    if stage == "publish":
        if response.get("snapshot_guid") != snapshot.guid or response.get("status") != "published":
            raise ValueError("publication acknowledgement mismatch")
        confirm(state, target, route.host, snapshot)
        return None
    if stage != "zfs_state":
        return "zfs_state", [remote("zfs_state")]

    publication = response.get("publication", {})
    snapshots = response.get("snapshots", [])
    if response.get("resume_token") or not snapshots or snapshots[-1]["guid"] != snapshot.guid:
        base = snapshots[-1]["guid"] if snapshots else None
        receive = route.command(package.pkgid, "zfs_receive", base_guid=base, **fields)
        return stream_action(response, state, target, snapshot, receive)
    if publication.get("published_guid") == snapshot.guid:
        confirm(state, target, route.host, snapshot)
        return None
    if publication.get("received_guid") != snapshot.guid:
        raise zfs.ZfsConflictError("unverified received generation")
    if catch_up(state, target):
        return "zfs_state", [route.command(package.pkgid, "zfs_state", method=route.method)]
    if route.method == "zfs-ftpsync" and publication.get("trace_guid") != snapshot.guid:
        root = Path(target["root"])
        project = root / "project"
        if project.is_symlink():
            raise zfs.ZfsConflictError("unsafe trace parent")
        trace = project / "trace"
        if state.get("published_guids"):
            trace = trace.resolve(strict=True)
        command = [sys.executable, "-m", "mirror.downstream.trace", "send", "--source", str(trace),
                   "--package", package.pkgid, "--snapshot-guid", snapshot.guid]
        return "trace_receive", [command, remote("trace_receive")]
    return "publish", [remote("publish")]


def cleanup(state: dict, hosts: set[str]) -> None:
    """Reclaim only owned, unreferenced generations after a successful reload."""
    for guid, record in state.get("bookmarks", {}).items():
        for host in set(record["references"]) - hosts:
            if not state.get("targets", {}).get(host, {}).get("transfer"):
                zfs.release_bookmark_reference(record["dataset"], guid, host, state)
    zfs.cleanup_bookmarks(state["dataset"], state)
    if not state.get("published_guids"):
        zfs.cleanup_snapshots(state["dataset"], mirror.conf.zfs_snapshot_keep, state)
    state.update(cleanup=False, next_cleanup=time.time() + 86400)


def refresh_replica(config: Path, package: Package, state: dict) -> None:
    """Only a disabled local writer can relay an SSH receiver's published view."""
    from mirror.downstream.receive import published_replica

    replica = published_replica(config, package.pkgid)
    if not replica:
        return
    dataset, guid, root = replica
    if state.get("latest") == guid:
        return
    if dataset != state.get("dataset", dataset):
        raise zfs.ZfsConflictError("replica dataset changed")
    zfs.adopt_received_snapshot(dataset, guid, state)
    state.update(dataset=dataset, generation=guid, revision=guid, latest=guid, root=str(root),
                 published_guids=[guid], receive_base_guid=guid, cleanup=True)
