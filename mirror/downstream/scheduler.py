"""Master-owned scheduling for independent, recoverable downstream jobs."""

import json
import random
import time
import uuid
from pathlib import Path

import mirror.config
import mirror.socket.worker as worker
from mirror.downstream import replication, zfs
from mirror.downstream.routes import Route, load_routes
from mirror.structure import Package

MAX_ACTIVE = 8


def checkpoint() -> None:
    """Persist state before dispatch and before acknowledging a worker result."""
    with mirror.config._reload_state_lock:
        payload = mirror.config._build_stat_payload(mirror.conf.name, mirror.packages)
        mirror.config._atomic_write_json(mirror.config.STAT_DATA_PATH, payload, mode=0o600)


def reply(result: dict) -> dict:
    """Validate the control envelope without including remote text in logs."""
    if not result.get("success"):
        raise RuntimeError("worker pipeline failed")
    response = json.loads(result["stdout"])
    if not isinstance(response, dict) or response.get("ok") is not True or not isinstance(response.get("result"), dict):
        raise ValueError("invalid peer response")
    return response["result"]


def check_hello(route: Route, response: dict) -> None:
    required = {"push"} if route.method == "push" else {"zfs-send", "zfs-incremental", "zfs-resume"}
    if route.method == "zfs-ftpsync":
        required.add("zfs-ftpsync")
    caps = response.get("capabilities")
    if response.get("protocol") != "mirrorpy" or response.get("version") != 1 or not isinstance(caps, list) or not required.issubset(caps):
        raise ValueError("incompatible downstream")


def retry(target: dict) -> None:
    """Back off without changing the pinned generation or confirmed base."""
    failures = target.get("failures", 0) + 1
    delay = min(3600, 5 * 2 ** min(failures, 10))
    target.update(failures=failures, retry_at=time.time() + random.uniform(delay / 2, delay), stage="retry")


def advance_push(package: Package, route: Route, target: dict, result: dict | None) -> tuple[str, list[list[str]]] | None:
    """A successful push means the trigger was accepted, not that the pull finished."""
    if result is not None:
        if not result.get("success"):
            raise RuntimeError("push command failed")
        if target["stage"] == "push":
            if route.protocol == "mirrorpy" and reply(result).get("status") not in ("started", "already_running", "accepted"):
                raise ValueError("push rejected")
            target.update(confirmed=target.pop("revision"), stage="done", failures=0)
            return None
        check_hello(route, reply(result))
    if "revision" not in target:
        target["revision"] = package.statusinfo.delivery["revision"]
    op = "hello" if route.protocol == "mirrorpy" and result is None else "push"
    return op, [route.command(package.pkgid, op, method="push")]


def poll_job(target: dict) -> dict | None:
    """Recheck retained results after progress to cover concurrent worker reaping."""
    job = target["job"]
    result = worker.get_result(job)
    if result is None and worker.get_progress(job).get("syncing") is False:
        result = worker.get_result(job)
        if result is None and time.time() - target["started"] > 30:
            return {"success": False, "returncodes": []}
    return result


class Scheduler:
    """Run bounded state transitions from the daemon loop."""

    def __init__(self, config: Path):
        self.config = config
        self.routes: dict[str, dict[str, Route]] = {}
        self.check_worker_at = 0.0
        self.ready = False
        self.maintenance: dict[str, float] = {}
        self.reload()

    def reload(self) -> None:
        try:
            self.routes = load_routes(self.config, set(mirror.packages.keys()))
            self.maintenance = {
                pkg.pkgid: 0 for pkg in mirror.packages.values()
                if isinstance(pkg, Package) and (pkg.statusinfo.delivery.get("dataset") or pkg.statusinfo.delivery.get("targets"))
            }
        except (OSError, ValueError) as exc:
            mirror.log.error("Downstream configuration disabled: %s", exc)
            self.routes = {}
            self.maintenance = {}

    def supported(self) -> bool:
        """Do not send new commands to a legacy worker."""
        if time.monotonic() >= self.check_worker_at:
            self.check_worker_at = time.monotonic() + 30
            self.ready = False
            caps = worker.status().get("capabilities", [])
            self.ready = "execute_pipeline" in caps and "pipeline_results" in caps
            if not self.ready:
                mirror.log.warning("Downstream delivery requires worker pipeline support")
        return self.ready

    def prepare(self, package: Package, routes: dict[str, Route]) -> None:
        """Serialize generation selection and pruning with sync start and reload."""
        state = package.statusinfo.delivery
        hosts = {route.host for route in routes.values() if route.method != "push"}
        with mirror.config._reload_state_lock:
            if package.is_syncing() or mirror.packages.get(package.pkgid) is not package:
                return
            if package.is_disabled():
                if routes and self.config.with_name("upstreams.json").is_file():
                    replication.refresh_replica(self.config, package, state)
            elif hosts and package.status == "ACTIVE" and not state.get("unverified"):
                if not state.get("revision") and not state.get("generation") and package.statusinfo.lastsuccesstime:
                    state.update(revision=package.statusinfo.lastsuccesstime, terminal=True)
                replication.prepare_generation(package, state)
            if state.get("dataset") and (
                state.get("cleanup") or self.maintenance.get(package.pkgid) == 0
                or state.get("next_cleanup", 0) <= time.time()
            ):
                checkpoint()
                replication.cleanup(state, hosts)
                checkpoint()
                self.maintenance[package.pkgid] = time.time()

    def retire(self, state: dict, routes: dict[str, Route]) -> set[str]:
        """Drain old jobs without dispatching commands to a reconfigured endpoint."""
        retiring = set()
        for host, target in list(state.get("targets", {}).items()):
            route = routes.get(host)
            if route and target.get("identity") == route.identity:
                continue
            retiring.add(host)
            if target.get("ack"):
                checkpoint()
                worker.acknowledge_result(target["ack"])
                with mirror.config._reload_state_lock:
                    del target["ack"]
                    checkpoint()
            if target.get("job"):
                result = poll_job(target)
                if result is None:
                    continue
                with mirror.config._reload_state_lock:
                    target["ack"] = target.pop("job")
                    target["returncodes"] = result.get("returncodes", [])
                    checkpoint()
                continue
            with mirror.config._reload_state_lock:
                if target.get("transfer"):
                    if "base" in target and target.get("stage") != "release":
                        # A disconnected receiver may still hold a resume token.
                        if target.get("stage") != "suspended":
                            target["stage"] = "suspended"
                            checkpoint()
                            mirror.log.warning("Restore downstream %s to finish the suspended transfer", host)
                        continue
                    replication.release_pins(state, target)
                for guid, record in state.get("bookmarks", {}).items():
                    if host in record["references"]:
                        zfs.release_bookmark_reference(record["dataset"], guid, host, state)
                state["targets"].pop(host)
                state["cleanup"] = True
                checkpoint()
        return retiring

    def tick(self) -> None:
        """Reconcile running jobs first so a busy host cannot block other peers."""
        if not self.routes and not self.maintenance:
            return
        try:
            if not self.supported():
                return
        except Exception as exc:
            mirror.log.warning("Downstream worker unavailable (%s)", type(exc).__name__)
            return
        pending = []
        for pkgid in dict.fromkeys((*self.routes, *self.maintenance)):
            routes = self.routes.get(pkgid, {})
            package = mirror.packages.get(pkgid)
            if package is None:
                continue
            try:
                retiring = self.retire(package.statusinfo.delivery, routes)
            except Exception as exc:
                mirror.log.warning("Pending downstream retirement for %s (%s)", pkgid, type(exc).__name__)
                continue
            prepared = True
            try:
                self.prepare(package, routes)
            except Exception as exc:
                prepared = False
                mirror.log.warning("Downstream generation %s unavailable (%s)", pkgid, type(exc).__name__)
            if package.is_disabled() and not package.statusinfo.delivery.get("published_guids"):
                continue
            state = package.statusinfo.delivery
            for route in routes.values():
                if route.host in retiring:
                    continue
                revision = state.get("revision" if route.method == "push" else "generation")
                if route.method == "push" and state.get("terminal"):
                    revision = None
                target = state.get("targets", {}).get(route.host, {})
                if target.get("job") or target.get("ack") or target.get("stage") == "release":
                    pending.append((package, route, target))
                elif (prepared or route.method == "push" and not package.is_disabled()) and target.get("retry_at", 0) <= time.time() and (
                    target.get("revision") or revision and revision != target.get("confirmed")
                ):
                    pending.append((package, route, target))
        pending.sort(key=lambda item: not (item[2].get("job") or item[2].get("ack")))
        for package, route, target in pending[:MAX_ACTIVE]:
            try:
                self.step(package, route, target)
            except Exception as exc:
                mirror.log.error("Downstream %s/%s unavailable (%s)", package.pkgid, route.host, type(exc).__name__)

    def step(self, package: Package, route: Route, target: dict) -> None:
        """Persist an opaque attempt ID before handing any commands to the worker."""
        if target.get("ack"):
            checkpoint()
            worker.acknowledge_result(target["ack"])
            with mirror.config._reload_state_lock:
                del target["ack"]
                checkpoint()
            if not target.get("job"):
                return
        result = poll_job(target) if target.get("job") else None
        if target.get("job") and result is None:
            return
        with mirror.config._reload_state_lock:
            if mirror.packages.get(package.pkgid) is not package:
                return
            state = package.statusinfo.delivery
            state.setdefault("targets", {})[route.host] = target
            target["identity"] = route.identity
            if target.get("stage") == "release":
                checkpoint()
                replication.release_confirmed(state, target, route.host)
                checkpoint()
                return
            if result is not None:
                target["ack"] = target.pop("job")
                target["returncodes"] = result.get("returncodes", [])
            try:
                if route.method == "push":
                    action = advance_push(package, route, target, result)
                else:
                    response = reply(result) if result is not None else None
                    if response is not None and target["stage"] == "hello":
                        check_hello(route, response)
                    action = replication.advance(package, route, target, response)
            except Exception as exc:
                retry(target)
                mirror.log.warning("Delivery %s/%s failed (%s), exit codes %s", package.pkgid, route.host, type(exc).__name__, target.get("returncodes"))
                action = None
            if action:
                stage, commands = action
                job = "_transfer-" + uuid.uuid4().hex
                target.update(job=job, stage=stage, started=time.time())
            checkpoint()
        if action:
            worker.execute_pipeline(job, commands, {}, uid=mirror.conf.uid, gid=mirror.conf.gid, capture_output=route.protocol == "mirrorpy")
