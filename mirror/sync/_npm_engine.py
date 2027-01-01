from ._npm_checkpoint import CheckpointClient
from ._npm_registry import PAGE_SIZE, Missing, RateLimited, Registry, RegistryError, RunLimit, Tarball, package_name, parse_files
from ._npm_state import MAX_DELETIONS, MAX_RETRIES, Progress, Settings
from ._npm_storage import Store

import logging
import math
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, nullcontext
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path

_LOG = logging.getLogger(__name__)
_MAX_LOCAL = 100_000
_REQUEST_BUDGET = 250_000
# Full package documents can be large. Share a separate HTTP pool across
# these coordinators so even a single package can download versions in parallel.
_MAX_ACTIVE_PACKAGES = 4


def _raise_retry_failures(state: Progress) -> None:
    """Reject a completed run while package failures remain outstanding."""
    failures = [item["since"] for item in state.retry.values() if item["attempts"]]
    if failures:
        raise RuntimeError(
            f"{len(failures)} npm packages awaiting retry, "
            f"oldest {int(time.time()) - min(failures)}s"
        )


@dataclass(frozen=True)
class _Task:
    name: str
    revision: str = ""
    deleted: bool = False
    local_only: bool = False
    inspect_local: bool = False
    observed: bool = False


class _DeferRemoval(RegistryError):
    """An independent confirmation must wait for a later pass."""


def _read_local(store: Store, name: str) -> tuple[dict | None, dict[str, Tarball]]:
    try:
        doc = store.read_index(name)
        return doc, parse_files(name, doc, local=True) if doc is not None else {}
    except (ValueError, RecursionError):
        _LOG.warning("Refetching invalid local npm metadata for %s", name)
        return None, {}


def _unpublished(document: dict, name: str) -> bool:
    times = document.get("time")
    withdrawal = times.get("unpublished") if isinstance(times, dict) else None
    return (
        document.get("name") == name and isinstance(withdrawal, dict)
        and isinstance(withdrawal.get("time"), str) and bool(withdrawal["time"])
        and document.get("versions", {}) == {}
    )


def _check_revision(expected: str, actual: str) -> None:
    if not expected or actual == expected:
        return
    old, _, _ = expected.partition("-")
    new, _, _ = actual.partition("-")
    if not old.isdecimal() or not new.isdecimal() or int(new) <= int(old):
        raise RegistryError("npm metadata has not caught up with the expected revision")


class _Mirror:
    """Process one scheduled run or a standalone maintenance pass."""

    def __init__(self, settings: Settings, store: Store, registry: Registry, pool: ThreadPoolExecutor, state: Progress, save: Callable[[dict], None] | None) -> None:
        self.settings = settings
        self.store = store
        self.registry = registry
        self.pool = pool
        self.state = state
        self.save = save
        self.removed = 0

    def _checkpoint(self) -> None:
        if self.save:
            self.save(asdict(self.state))

    def _archive_ready(self, archive: Tarball, rehash: bool) -> bool:
        self.registry.check_budget()
        try:
            if not rehash and not self.store.needs_check(archive.path):
                return True
            with self.store.open_file(archive.path) as stream:
                if archive.matches(stream):
                    self.store.record_size(stream)
                    return True
            _LOG.info("Replacing npm archive with mismatched digest: %s", archive.path)
        except FileNotFoundError:
            pass
        return False

    def _ensure_archive(self, archive: Tarball, rehash: bool) -> None:
        if self._archive_ready(archive, rehash):
            return
        with self.store.stage(archive.path) as output:
            self.registry.download(archive, output)

    def _publish(self, document: dict, files: dict[str, Tarball], old: dict[str, Tarball], *, verify: bool = False, cached: bool = False) -> None:
        name = document["name"]
        changed = not cached
        required = {}
        for version, archive in files.items():
            required[archive] = required.get(archive, False) or verify or old.get(version) != archive
            dist = document["versions"][version]["dist"]
            public = self.settings.base + archive.path
            if dist["tarball"] != public:
                dist["tarball"] = public
                changed = True
        by_path = {archive.path: archive for archive in old.values()}
        replacements = [archive for archive in required if archive.path in by_path and archive != by_path[archive.path]]
        for archive in replacements:
            del required[archive]
        work = iter(required.items())
        while chunk := list(islice(work, self.settings.concurrency)):
            futures = [self.pool.submit(self._ensure_archive, archive, rehash) for archive, rehash in chunk]
            wait(futures)
            for future in futures:
                future.result()
        # A failed sibling download must leave every digest in the published
        # index usable. Hold conflicting paths in staging until all are verified.
        with self.store.replacements(name) if replacements else nullcontext() as backup:
            with ExitStack() as staged:
                for archive in replacements:
                    if not self._archive_ready(archive, True):
                        output = staged.enter_context(self.store.stage(archive.path, backup=backup))
                        self.pool.submit(self.registry.download, archive, output).result()
            if changed:
                self.store.publish_index(name, document)

    def _removal(self, task: _Task, old: dict[str, Tarball], files: dict[str, Tarball], revision: str) -> dict | None:
        keep = {archive.path for archive in files.values()}
        known = {archive.path for archive in old.values()}
        extras = self.store.tarballs(task.name) - keep
        prefix = f"{task.name}/-/{task.name.rsplit('/', 1)[-1]}-"
        paths = sorted(
            path.rsplit("/", 1)[1] for path in extras
            if path in known or (not revision and path.startswith(prefix)) or self.store.has_recorded_size(path)
        )
        if revision and not paths and old.keys() <= files.keys():
            return None
        return {"revision": revision, "deleted": task.deleted, "paths": paths}

    def _prepare(self, task: _Task, verify: bool = False) -> dict | None:
        self.registry.check_budget()
        name = package_name(task.name)
        previous, old = _read_local(self.store, name)
        previous_revision = previous["_rev"] if previous else ""
        cached = previous is not None and task.inspect_local and (verify or previous_revision == task.revision)
        if cached:
            document, files = previous, old
        else:
            del previous
            try:
                document = self.pool.submit(self.registry.document, name).result()
                if _unpublished(document, name):
                    raise Missing("npm package is unpublished")
            except Missing:
                if not previous_revision and not self.store.tarballs(name):
                    try:
                        with self.store.open_file(f"{name}/index.json"):
                            pass
                    except FileNotFoundError:
                        # The replication catalog can include unpublished records.
                        return None
                if self.save is None or not (task.deleted or task.local_only):
                    raise
                if self.state.phase != "incremental":
                    raise _DeferRemoval("waiting for initial catch-up")
                if task.local_only and not task.observed:
                    raise _DeferRemoval("waiting for a separate absence check")
                return self._removal(task, old, {}, "")
            files = parse_files(name, document)
            # Replication revisions can lead the public document even for
            # long-lived packages. Treat them as refresh hints for additions.
            _check_revision(previous_revision, document["_rev"])
            if task.deleted:
                _check_revision(task.revision, document["_rev"])
        if self.save is not None and (previous_revision or self.state.phase == "incremental"):
            removal = self._removal(task, old, files, document["_rev"])
            if removal:
                _check_revision(task.revision, document["_rev"])
                if self.state.phase != "incremental":
                    raise _DeferRemoval("waiting for initial catch-up")
                return removal
        self._publish(document, files, old, verify=verify, cached=cached)
        return None

    def _confirm_absence(self, name: str, deleted: bool) -> None:
        if not deleted and self.registry.lookup([name]):
            raise RegistryError("Package reappeared in the npm catalog")
        try:
            document = self.registry.document(name)
        except Missing:
            return
        if not deleted or not _unpublished(document, name):
            raise RegistryError("Package reappeared in the npm registry")

    def _apply_removal(self, name: str, entry: dict) -> None:
        revision = entry["revision"]
        if revision:
            current = self.registry.document(name)
            files = parse_files(name, current)
            if current["_rev"] != revision:
                raise RegistryError("npm revision changed during removal confirmation")
            required = {archive.path for archive in files.values()}
            if any(f"{name}/-/{filename}" in required for filename in entry["paths"]):
                raise RegistryError("npm archive is still referenced")
            previous, old = _read_local(self.store, name)
            if previous:
                _check_revision(previous["_rev"], revision)
            self._publish(current, files, old)
        else:
            self._confirm_absence(name, entry["deleted"])
            self.store.remove(f"{name}/index.json")
        for filename in entry["paths"]:
            self.store.remove(f"{name}/-/{filename}")
        _LOG.info("Removed %d obsolete npm archives for %s (package withdrawn: %s)",
                  len(entry["paths"]), name, not revision)

    def _retry(self, task: _Task, reason: RegistryError) -> None:
        deferred = isinstance(reason, _DeferRemoval)
        if deferred and self.state.phase == "catchup":
            # A long initial sync can span more withdrawals than fit in the
            # retry queue. Replay the feed from the first affected page.
            if self.state.revisit_seq is None:
                self.state.revisit_seq = self.state.last_seq
            self.state.retry.pop(task.name, None)
            return
        attempts = self.state.retry.get(task.name, {})
        now = int(time.time())
        if not attempts and len(self.state.retry) >= MAX_RETRIES:
            oldest = min(item["since"] for item in self.state.retry.values())
            raise RuntimeError(f"npm retry queue full ({MAX_RETRIES}, oldest {now - oldest}s), cursor retained: {reason}") from reason
        count = 0 if deferred else attempts.get("attempts", 0) + 1
        self.state.retry[task.name] = {
            "since": attempts.get("since", now), "attempts": count,
            "due": 0 if deferred else now + min(86400, 60 * 2 ** min(count - 1, 11)),
            "revision": task.revision, "deleted": task.deleted, "local_only": task.local_only,
            "observed": task.observed or (deferred and task.local_only),
        }
        if deferred:
            _LOG.info("Deferring npm removal for %s: %s", task.name, reason)
        else:
            _LOG.warning("Retrying npm package %s later (attempt %d): %s", task.name, count, reason)

    def _finish_pending(self, pending: dict | None = None) -> None:
        entries = pending if pending is not None else self.state.pending
        count = sum(len(item["paths"]) + int(not item["revision"]) for item in entries.values())
        proposed = self.removed + count
        if proposed > MAX_DELETIONS:
            self.state.blocked_deletions = proposed
            self._checkpoint()
            raise RuntimeError(f"Refusing {proposed} npm deletions, cursor retained for operator review")
        if pending is not None:
            self.state.pending = pending
            self._checkpoint()
        for name, entry in self.state.pending.items():
            try:
                self._apply_removal(name, entry)
            except RegistryError as exc:
                local_only = not entry["deleted"] and not entry["revision"]
                self._retry(_Task(name, entry["revision"], entry["deleted"], local_only, observed=local_only), exc)
            else:
                self.state.retry.pop(name, None)
        self.removed += count
        self.state.pending.clear()

    def _batch(self, tasks: Iterable[_Task], *, verify: bool = False) -> None:
        pending = {}
        coordinators = ThreadPoolExecutor(max_workers=min(_MAX_ACTIVE_PACKAGES, self.settings.concurrency))
        try:
            futures = [(task, coordinators.submit(self._prepare, task, verify)) for task in tasks]
            for task, future in futures:
                try:
                    removal = future.result()
                except RegistryError as exc:
                    if not self.save:
                        raise
                    self._retry(task, exc)
                    continue
                if removal is not None:
                    pending[task.name] = removal
                else:
                    self.state.retry.pop(task.name, None)
        finally:
            coordinators.shutdown(cancel_futures=True)
        if pending:
            self._finish_pending(pending)

    def _retry_due(self, *, deferred_only: bool = False) -> None:
        now = time.time()
        due = [
            _Task(name, item["revision"], item["deleted"], item["local_only"], observed=item["observed"])
            for name, item in self.state.retry.items()
            if item["due"] <= now and (
                (item["attempts"] and not deferred_only)
                or (not item["attempts"] and self.state.phase == "incremental")
            )
        ]
        for start in range(0, len(due), PAGE_SIZE):
            self._batch(due[start:start + PAGE_SIZE])
            self._checkpoint()

    def _initial(self) -> None:
        state = self.state
        if state.initial_seq is None:
            state.initial_seq, _ = self.registry.status()
            state.last_seq = state.initial_seq
            self._checkpoint()
        while state.phase == "initial":
            page, end = self.registry.catalog(state.last_key, PAGE_SIZE)
            self._batch(_Task(name, rev) for name, rev in page)
            if page:
                state.last_key = page[-1][0]
                state.copied += len(page)
            if end:
                state.target, _ = self.registry.status()
                if state.target < state.last_seq:
                    raise RegistryError("npm registry sequence went backwards")
                state.phase = "catchup"
            self._checkpoint()
            _LOG.info("npm initial catalog processed %d packages", state.copied)
        self._changes(state.target)
        state.phase = "incremental"
        state.last_key = ""
        if state.revisit_seq is not None:
            state.last_seq = state.revisit_seq
            state.revisit_seq = None
        self._checkpoint()
        self._changes(state.target)

    def _changes(self, target: int, *, one_page: bool = False) -> None:
        while self.state.last_seq < target:
            changes, sequence = self.registry.changes(self.state.last_seq, target)
            self._batch(_Task(name, rev, deleted) for name, (rev, deleted) in changes.items())
            self.state.last_seq = sequence
            self._checkpoint()
            _LOG.info("npm changes processed through %d of %d", sequence, target)
            if one_page:
                return

    def _scan(self, total: int, interval: int) -> None:
        state = self.state
        now = int(time.time())
        if not state.scan_started:
            state.scan_started = now
        elapsed = max(0, now - state.scan_started)
        if state.scan_completed >= state.scan_started and elapsed < self.settings.scan_interval:
            return
        if state.scan_completed >= state.scan_started:
            state.scan_started, elapsed = now, 0
        remaining = max(1, 2 * total - state.scan_count)
        if elapsed > self.settings.scan_interval:
            _LOG.warning("npm scan overdue by %ds, approximately %d names left", elapsed - self.settings.scan_interval, remaining)
        runs = max(1, (self.settings.scan_interval - elapsed) // max(1, interval))
        budget = min(_MAX_LOCAL, max(1, math.ceil(remaining / runs)))
        if state.scan_phase == "rewrite" or elapsed >= self.settings.scan_interval or state.scan_count >= 2 * total:
            budget = _MAX_LOCAL
        while state.scan_phase in ("catalog", "rewrite") and budget:
            page, end = self.registry.catalog(state.scan_cursor, min(budget, PAGE_SIZE))
            self._batch(_Task(name, rev, inspect_local=True) for name, rev in page if name not in state.retry)
            if page:
                state.scan_cursor = page[-1][0]
                state.scan_count += len(page)
                budget -= len(page)
            if end:
                state.scan_target, _ = self.registry.status()
                state.scan_phase = "reconcile"
                state.scan_cursor = ""
            self._checkpoint()
        if state.scan_phase == "reconcile":
            self._changes(state.scan_target)
            state.scan_phase = "local"
            self._checkpoint()
        if state.scan_phase == "local" and budget:
            self._scan_local(budget)
        if state.scan_count:
            _LOG.info("npm scan processed %d entries, approximately %d remaining", state.scan_count, max(0, 2 * total - state.scan_count))

    def _scan_local(self, budget: int) -> None:
        state = self.state
        with closing(self.store.iter_packages(state.scan_cursor, state.root_offset, state.scope_offset)) as names:
            next_entry = next(names, None)
            while next_entry and budget:
                page = []
                while next_entry and len(page) < min(budget, PAGE_SIZE):
                    page.append(package_name(next_entry[0]))
                    next_entry = next(names, None)
                found = self.registry.lookup(page)
                self._batch(_Task(name, local_only=True) for name in page
                            if name not in found and not state.retry.get(name, {}).get("local_only"))
                state.scan_count += len(page)
                budget -= len(page)
                if next_entry:
                    state.scan_cursor, state.root_offset, state.scope_offset = next_entry
                    self._checkpoint()
            if next_entry:
                return
        state.scan_completed = int(time.time())
        _LOG.info("npm scan completed in %ds (%d entries)", state.scan_completed - state.scan_started, state.scan_count)
        state.scan_cursor, state.scan_phase = "", "catalog"
        state.root_offset = state.scope_offset = state.scan_target = state.scan_count = 0
        self._checkpoint()

    def sync(self, interval: int) -> None:
        """Resume interrupted work and synchronize through a finite high-water mark."""
        if self.state.blocked_deletions:
            raise RuntimeError(f"Operator review required for {self.state.blocked_deletions} proposed npm deletions")
        if self.state.retry_at > time.time():
            raise RateLimited(self.state.retry_at)
        self.state.retry_at = 0
        try:
            self._sync(interval)
        except RateLimited as exc:
            self.state.retry_at = exc.until
            self._checkpoint()
            raise

    def _sync(self, interval: int) -> None:
        if self.state.pending:
            self._finish_pending()
            self._checkpoint()
        self._retry_due()
        if self.state.phase != "incremental":
            self._initial()
            self._retry_due(deferred_only=True)
        else:
            target, total = self.registry.status()
            if target < self.state.last_seq:
                raise RegistryError("npm registry sequence went backwards")
            self._changes(target, one_page=True)
            self._scan(total, interval)
            self._changes(target)
        _raise_retry_failures(self.state)

    def maintain(self, mode: str) -> None:
        """Run a standalone verification or refresh without daemon state."""
        if mode == "verify":
            with closing(self.store.iter_packages()) as entries:
                while page := list(islice(entries, PAGE_SIZE)):
                    self._batch((_Task(name, inspect_local=True) for name, _, _ in page), verify=True)
            return
        after = ""
        while True:
            page, end = self.registry.catalog(after, PAGE_SIZE)
            self._batch(_Task(name, rev) for name, rev in page)
            if end:
                return
            after = page[-1][0]


def run(
    settings: Settings,
    syncrate: int,
    max_runtime: int,
    mode: str,
    run_dir: Path | None = None,
) -> None:
    """Perform one exclusive worker run or one-shot maintenance operation.

    Args:
        settings: Validated worker settings.
        syncrate: Scheduling interval used to apportion rolling scan work.
        max_runtime: Global watchdog limit in seconds or zero when disabled.
        mode: Scheduled sync, full metadata refresh or digest verification.
        run_dir: Private npm checkpoint channel for scheduled synchronization.

    Returns:
        None after all work for this run is safely committed.
    """
    if mode == "sync" and run_dir is None:
        raise ValueError("npm sync requires a checkpoint run directory")
    with Store(settings.dst) as store, ThreadPoolExecutor(max_workers=settings.concurrency) as pool:
        if mode != "sync":
            _Mirror(settings, store, Registry(), pool, Progress.start(settings, None), None).maintain(mode)
            return
        assert run_dir is not None
        with CheckpointClient(run_dir) as client:
            state = Progress.load(client.state)
            if state.identity != settings.identity or state.publication != settings.publication:
                raise ValueError("npm worker checkpoint does not match its parameters")
            deadline = None
            if max_runtime > 0:
                deadline = time.monotonic() + max_runtime - min(90, max_runtime / 5)
            registry = Registry(deadline, _REQUEST_BUDGET)
            try:
                _Mirror(settings, store, registry, pool, state, client.save).sync(syncrate or 3600)
            except RunLimit:
                _raise_retry_failures(state)
                _LOG.info("npm run budget reached, resuming from last acknowledged batch next time")


if __name__ == "__main__":
    from .npm import npm_cmd

    npm_cmd()
