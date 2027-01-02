import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import mirror
from mirror.downstream import scheduler
from mirror.structure import Package, PackageSettings


@pytest.fixture
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple:
    package = Package("debian", "demo", "ACTIVE", "", "rsync", 60, [], PackageSettings(False, "", ""))
    package.statusinfo.delivery["revision"] = 1
    config = tmp_path / "config.json"
    peer = {"user": "mirror", "identity_file": "/key", "packages": {"debian": {}}}
    (tmp_path / "downstreams.json").write_text(json.dumps({"a": peer, "b": dict(peer, protocol="mirrorpy")}))
    monkeypatch.setattr(mirror, "packages", {"debian": package}, raising=False)
    monkeypatch.setattr(mirror, "conf", SimpleNamespace(uid=1000, gid=1000, name="test"), raising=False)
    monkeypatch.setattr(mirror.config, "STAT_DATA_PATH", tmp_path / "stat.json", raising=False)
    worker = Mock()
    worker.status.return_value = {"capabilities": ["execute_pipeline", "pipeline_results"]}
    worker.get_result.return_value = None
    worker.get_progress.return_value = {"syncing": True}
    monkeypatch.setattr(scheduler, "worker", worker)
    return scheduler.Scheduler(config), package, worker


def test_dispatch_resume_and_confirm(delivery: tuple) -> None:
    dispatcher, package, worker = delivery
    dispatcher.tick()
    assert worker.execute_pipeline.call_count == 2
    targets = package.statusinfo.delivery["targets"]
    assert targets["a"]["stage"] == "push"
    assert targets["b"]["stage"] == "hello"
    restarted = scheduler.Scheduler(dispatcher.config)
    restarted.tick()
    assert worker.execute_pipeline.call_count == 2
    hello = {"protocol": "mirrorpy", "version": 1, "capabilities": ["push"]}
    worker.get_result.return_value = {"success": True, "stdout": json.dumps({"ok": True, "result": hello})}
    restarted.tick()
    assert targets["a"]["confirmed"] == 1
    assert targets["b"]["stage"] == "push"
    worker.get_result.return_value = {"success": True, "stdout": '{"ok":true,"result":{"status":"started"}}'}
    restarted.tick()
    restarted.tick()
    restarted.tick()
    assert targets["b"]["confirmed"] == 1
    assert worker.execute_pipeline.call_count == 3
    assert worker.acknowledge_result.call_count == 3
    saved = json.loads(mirror.config.STAT_DATA_PATH.read_text())
    assert saved["packages"]["debian"]["status"]["statusinfo"]["delivery"]["targets"] == targets


def test_failure_is_independent(delivery: tuple) -> None:
    dispatcher, package, worker = delivery
    dispatcher.tick()
    worker.get_result.return_value = {"success": False, "returncodes": [255]}
    dispatcher.tick()
    dispatcher.tick()
    target = package.statusinfo.delivery["targets"]["a"]
    assert target["stage"] == "retry" and "confirmed" not in target
    assert target["returncodes"] == [255]
    assert package.status == "ACTIVE"
    assert worker.execute_pipeline.call_count == 2


def test_old_worker_leaves_route_queued(delivery: tuple) -> None:
    dispatcher, package, worker = delivery
    worker.status.return_value = {}
    dispatcher.tick()
    worker.execute_pipeline.assert_not_called()
    assert package.statusinfo.delivery == {"revision": 1}


def test_full_send_catches_up_before_publishing(delivery: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    from mirror.downstream import zfs
    from mirror.downstream.routes import Route

    dispatcher, package, worker = delivery
    route = Route("peer", "mirror", "/key", 22, "mirrorpy", "zfs")
    dispatcher.routes = {"debian": {"peer": route}}
    snapshots = {}
    events = []

    def fake_zfs(args: list[str]) -> str:
        events.append(args)
        if args[0] == "snapshot":
            snapshots[args[1]] = str(len(snapshots) + 101)
        if args[0] == "holds":
            return "".join(f"{name}\t{tag}\tnow\n" for op, tag, name in (e for e in events if e[0] == "hold") if name == args[-1])
        if args[0] == "get":
            if "#" in args[-1]:
                return args[-1].split("-")[-1]
            return f"guid\t{snapshots[args[-1]]}\ncreation\t1"
        return ""

    def complete(**response: object) -> None:
        worker.get_result.return_value = {"success": True, "stdout": json.dumps({"ok": True, "result": response})}
        dispatcher.tick()

    monkeypatch.setattr(zfs, "run_zfs", fake_zfs)
    monkeypatch.setattr(zfs, "resolve_dataset", lambda path: "tank/source")
    monkeypatch.setattr(mirror.conf, "zfs_snapshot_keep", 3, raising=False)
    dispatcher.tick()
    target = package.statusinfo.delivery["targets"]["peer"]
    complete(protocol="mirrorpy", version=1, capabilities=["zfs-send", "zfs-incremental", "zfs-resume"])
    complete(status="not_initialized")
    first = next(iter(snapshots))
    assert worker.execute_pipeline.call_args.args[1][0] == ["zfs", "send", first]
    package.statusinfo.delivery["revision"] = 2
    complete(status="received", snapshot_guid="101")
    received = {"status": "ready", "snapshots": [{"guid": "101"}], "publication": {"received_guid": "101"}}
    complete(**received)
    complete(**received)
    last = list(snapshots)[-1]
    assert worker.execute_pipeline.call_args.args[1][0] == ["zfs", "send", "-i", first, last]
    assert "confirmed" not in target
    complete(status="received", snapshot_guid="102")
    complete(status="ready", snapshots=[{"guid": "102"}], publication={"received_guid": "102"})
    assert target["stage"] == "publish"
    complete(status="published", snapshot_guid="102")
    dispatcher.tick()
    dispatcher.tick()
    assert target["confirmed_guid"] == "102" and target["stage"] == "done"
    assert not package.statusinfo.delivery["jobs"]
    assert [cmd[0] for cmd in events if cmd[0] in {"hold", "release", "bookmark"}] == [
        "hold", "hold", "bookmark", "release", "release",
    ]


def test_route_removal_waits_for_worker_and_ack(delivery: tuple) -> None:
    dispatcher, package, worker = delivery
    dispatcher.tick()
    targets = package.statusinfo.delivery["targets"]
    (dispatcher.config.parent / "downstreams.json").unlink()
    dispatcher.reload()
    dispatcher.tick()
    assert len(targets) == 2
    worker.get_result.return_value = {"success": False, "returncodes": [255]}
    dispatcher.tick()
    dispatcher.tick()
    assert not targets
    assert worker.acknowledge_result.call_count == 2
    assert worker.execute_pipeline.call_count == 2


def test_inbound_push_is_terminal(delivery: tuple) -> None:
    dispatcher, package, worker = delivery
    package.statusinfo.delivery["terminal"] = True
    dispatcher.tick()
    worker.execute_pipeline.assert_not_called()


def test_removed_interrupted_route_keeps_resume_references(delivery: tuple) -> None:
    dispatcher, package, worker = delivery
    target = {"stage": "retry", "transfer": "reserved", "base": None, "ack": "completed"}
    state = package.statusinfo.delivery
    state["targets"] = {"old": target}
    assert dispatcher.retire(state, {}) == {"old"}
    dispatcher.retire(state, {})
    assert state["targets"]["old"]["stage"] == "suspended"
    assert target["transfer"] == "reserved"
    worker.acknowledge_result.assert_called_once_with("completed")


def test_first_ffts_noop_does_not_bootstrap(delivery: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    import mirror.sync
    from mirror.downstream.routes import Route

    dispatcher, package, worker = delivery
    package.status = "SYNC"
    package.statusinfo.delivery.clear()
    monkeypatch.setattr(mirror.logger, "close_logger", lambda logger: None)
    monkeypatch.setattr(mirror.event, "post_event", Mock())
    mirror.sync.on_sync_done(package.pkgid, True, 0, unchanged=True)
    assert package.statusinfo.lastsuccesstime > 0
    dispatcher.routes = {"debian": {"peer": Route("peer", "mirror", "/key", 22, "mirrorpy", "zfs")}}
    create = Mock()
    monkeypatch.setattr(scheduler.zfs, "resolve_dataset", create)
    dispatcher.tick()
    create.assert_not_called()
    worker.execute_pipeline.assert_not_called()
