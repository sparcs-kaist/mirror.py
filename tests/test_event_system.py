import threading
import time

from mirror import event


def test_event_system() -> None:
    """Public dispatch returns before completion and respects off on the next post."""
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    results = []

    def on_sync_finished(package_id: str, status: str) -> None:
        started.set()
        release.wait(timeout=5)
        results.append((package_id, status))

    @event.listener("sync_finished", priority=100)
    def mark_finished(package_id: str, status: str) -> None:
        finished.set()

    event.on("sync_finished", on_sync_finished)
    try:
        event.post_event("sync_finished", "pkg_123", status="success")
        assert started.wait(timeout=2)
        assert not finished.is_set()
        release.set()
        assert finished.wait(timeout=2)

        event.off("sync_finished", on_sync_finished)
        finished.clear()
        event.post_event("sync_finished", "pkg_456", status="fail")
        assert finished.wait(timeout=2)
        assert results == [("pkg_123", "success")]
    finally:
        release.set()
        event.off("sync_finished", on_sync_finished)
        event.off("sync_finished", mark_finished)


def test_post_event_passes_payload_positional_args():
    """Listeners must receive positional payload args from post_event."""
    from mirror.event import off, on, post_event

    received = []

    def listener(*args, **kwargs):
        received.append((args, kwargs))

    on("test.payload", listener)
    try:
        post_event("test.payload", "pkg", "ACTIVE", wait=True)
    finally:
        off("test.payload", listener)

    assert received == [(("pkg", "ACTIVE"), {})]


def test_pre_listener_observes_pre_mutation_status():
    """Package.set_status must fire PRE before mutating .status (wait=True)."""
    from mirror.event import off, on
    from mirror.structure import Package

    pkg = Package.__new__(Package)
    pkg.pkgid = "evt_test"
    pkg.name = "EvtTest"
    pkg.status = "UNKNOWN"
    pkg.timestamp = 0.0
    pkg.statusinfo = Package.StatusInfo()
    pkg.disabled = False

    pre_observed = []
    post_observed = []
    posted = threading.Event()

    def pre_listener(p, new_status, **kwargs):
        # PRE must run BEFORE .status was mutated to new_status
        pre_observed.append((p.status, new_status))

    def post_listener(p, new_status, **kwargs):
        post_observed.append((p.status, new_status))
        posted.set()

    on("MASTER.PACKAGE_STATUS_UPDATE.PRE", pre_listener)
    on("MASTER.PACKAGE_STATUS_UPDATE.POST", post_listener)
    try:
        pkg.set_status("ACTIVE")
        assert posted.wait(2)
    finally:
        off("MASTER.PACKAGE_STATUS_UPDATE.PRE", pre_listener)
        off("MASTER.PACKAGE_STATUS_UPDATE.POST", post_listener)

    assert pre_observed == [("UNKNOWN", "ACTIVE")], (
        f"PRE should observe pre-mutation status; got {pre_observed}"
    )
    assert post_observed == [("ACTIVE", "ACTIVE")]


def test_once_listener_is_claimed_before_async_execution():
    """Concurrent posts must submit a one-shot listener only once."""
    manager = event.EventManager(max_workers=2)
    release = threading.Event()
    calls = []

    def one_shot():
        release.wait(timeout=1.0)
        calls.append("called")

    manager.once("test.once", one_shot)
    try:
        manager.post_event("test.once")
        manager.post_event("test.once")
        release.set()
    finally:
        manager.shutdown()

    assert calls == ["called"]


def test_once_listener_can_be_removed_with_original_callback():
    """off() must accept the callback originally passed to once()."""
    manager = event.EventManager()
    calls = []

    def one_shot():
        calls.append("called")

    manager.once("test.once.off", one_shot)
    manager.off("test.once.off", one_shot)
    try:
        manager.post_event("test.once.off", wait=True)
    finally:
        manager.shutdown()

    assert calls == []


def test_waiting_event_runs_listeners_in_priority_order():
    """wait=True must preserve priority order through listener completion."""
    manager = event.EventManager(max_workers=2)
    calls = []

    def first():
        time.sleep(0.05)
        calls.append("first")

    def second():
        calls.append("second")

    manager.on("test.priority.wait", second, priority=20)
    manager.on("test.priority.wait", first, priority=10)
    try:
        manager.post_event("test.priority.wait", wait=True)
    finally:
        manager.shutdown()

    assert calls == ["first", "second"]


def test_waiting_event_runs_inline_when_async_pool_is_saturated():
    """wait=True must not depend on an available asynchronous worker."""
    manager = event.EventManager(max_workers=1)
    async_started = threading.Event()
    release_async = threading.Event()
    sync_finished = threading.Event()
    caller_thread_ids = []
    listener_thread_ids = []

    def block_async_worker():
        async_started.set()
        release_async.wait(timeout=5.0)

    def sync_listener():
        listener_thread_ids.append(threading.get_ident())

    def post_waiting_event():
        caller_thread_ids.append(threading.get_ident())
        manager.post_event("test.pool.wait", wait=True)
        sync_finished.set()

    manager.on("test.pool.async", block_async_worker)
    manager.on("test.pool.wait", sync_listener)
    posting_thread = threading.Thread(target=post_waiting_event)
    try:
        manager.post_event("test.pool.async")
        assert async_started.wait(timeout=1.0)
        posting_thread.start()
        assert sync_finished.wait(timeout=1.0)
    finally:
        release_async.set()
        posting_thread.join(timeout=1.0)
        manager.shutdown()

    assert listener_thread_ids == caller_thread_ids


def test_async_event_returns_immediately_and_preserves_priority_order():
    """Async dispatch must return promptly and run its batch in priority order."""
    manager = event.EventManager(max_workers=2)
    release = threading.Event()
    first_started = threading.Event()
    calls = []

    def first():
        first_started.set()
        release.wait(timeout=1.0)
        calls.append("first")

    def second():
        calls.append("second")

    manager.on("test.priority.async", second, priority=20)
    manager.on("test.priority.async", first, priority=10)
    try:
        manager.post_event("test.priority.async")
        assert first_started.wait(timeout=1.0)
        assert calls == []
        release.set()
    finally:
        manager.shutdown()

    assert calls == ["first", "second"]


def test_nested_waiting_event_does_not_deadlock_single_worker():
    """A listener may synchronously post another event with one worker thread."""
    manager = event.EventManager(max_workers=1)
    calls = []

    def inner():
        calls.append("inner")

    def outer():
        manager.post_event("test.nested.inner", wait=True)
        calls.append("outer")

    manager.on("test.nested.inner", inner)
    manager.on("test.nested.outer", outer)
    try:
        manager.post_event("test.nested.outer", wait=True)
    finally:
        manager.shutdown()

    assert calls == ["inner", "outer"]


if __name__ == "__main__":
    test_event_system()
