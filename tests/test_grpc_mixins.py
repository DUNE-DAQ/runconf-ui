"""
Unit tests for the gRPC service mixins (runconf_ui.grpc_service.mixins).

  - LockedMixin: the service lock and the single backend worker thread.
  - QueueMixin: publishing StateUpdates and fanning them out to subscribers.

No conffwk dependency and no fixtures from conftest.py; the real
runconfschema messages are used.
"""

import asyncio
import threading
import time

import pytest
from runconfschema.main_controls_pb2 import RunconfCommandResponse
from runconfschema.state_pb2 import ResponseNodeStatus
from runconfschema.subscription_pb2 import ServerState, StateUpdate

from runconf_ui.grpc_service.mixins import LockedMixin, QueueMixin

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def locked():
    m = LockedMixin()
    yield m
    m._executor.shutdown(wait=True)


@pytest.fixture
def make_locked():
    """Factory for LockedMixins with custom arguments; shuts them all down."""
    made: list[LockedMixin] = []

    def _make(**kwargs) -> LockedMixin:
        m = LockedMixin(**kwargs)
        made.append(m)
        return m

    yield _make
    for m in made:
        m._executor.shutdown(wait=True)


@pytest.fixture
def queues():
    return QueueMixin()


def subscribe(mixin: QueueMixin, maxsize: int = 0) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
    mixin._subscribers.add(q)
    return q


def drain(q: asyncio.Queue) -> list:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def revisions(updates) -> list[int]:
    return [u.revision for u in updates]


def shutdown_update() -> dict:
    return {"shutdown": RunconfCommandResponse()}


def nodes_update() -> dict:
    return {"nodes": ResponseNodeStatus()}


def snapshot_update() -> dict:
    return {"snapshot": ServerState(config_open=True)}


# ---------------------------------------------------------------------------
# LockedMixin
# ---------------------------------------------------------------------------


class TestLockedMixinInit:
    def test_lock_starts_unlocked(self, locked):
        assert isinstance(locked._lock, asyncio.Lock)
        assert not locked._lock.locked()

    def test_default_executor_has_one_worker(self, locked):
        assert locked._executor._max_workers == 1

    def test_custom_max_workers(self, make_locked):
        assert make_locked(max_workers=3)._executor._max_workers == 3

    def test_instances_do_not_share_lock_or_executor(self, make_locked):
        a, b = make_locked(), make_locked()
        assert a._lock is not b._lock
        assert a._executor is not b._executor


@pytest.mark.asyncio
class TestRunInThread:
    async def test_returns_function_result(self, locked):
        assert await locked.run_in_thread(lambda: 42) == 42

    async def test_passes_positional_args(self, locked):
        assert await locked.run_in_thread(pow, 2, 10) == 1024

    async def test_runs_off_the_event_loop_thread(self, locked):
        name = await locked.run_in_thread(lambda: threading.current_thread().name)

        assert name != threading.current_thread().name
        assert name.startswith("runconf-backend")

    async def test_custom_thread_name_prefix(self, make_locked):
        m = make_locked(thread_name_prefix="my-prefix")

        name = await m.run_in_thread(lambda: threading.current_thread().name)

        assert name.startswith("my-prefix")

    async def test_cancelled_caller_waits_for_the_backend(self, locked):
        started, release, finished = threading.Event(), threading.Event(), []

        def work():
            started.set()
            release.wait(5)
            finished.append(True)

        call = asyncio.create_task(locked.run_in_thread(work))
        await asyncio.to_thread(started.wait, 2)
        call.cancel()
        await asyncio.sleep(0.05)
        assert not call.done()  # still waiting for the thread

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert finished == [True]

    async def test_exception_propagates_with_original_type(self, locked):
        def boom():
            raise KeyError("missing")

        with pytest.raises(KeyError, match="missing"):
            await locked.run_in_thread(boom)

    async def test_worker_survives_an_exception(self, locked):
        def boom():
            raise ValueError("bad")

        with pytest.raises(ValueError):
            await locked.run_in_thread(boom)

        assert await locked.run_in_thread(lambda: "still alive") == "still alive"

    async def test_every_call_uses_the_same_backend_thread(self, locked):
        names = await asyncio.gather(
            *(locked.run_in_thread(lambda: threading.get_ident()) for _ in range(5))
        )

        assert len(set(names)) == 1

    async def test_single_worker_serialises_calls(self, locked):
        active = 0
        peak = 0
        guard = threading.Lock()

        def work():
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with guard:
                active -= 1

        await asyncio.gather(*(locked.run_in_thread(work) for _ in range(4)))

        assert peak == 1

    async def test_more_workers_allow_parallel_calls(self, make_locked):
        m = make_locked(max_workers=2)
        # Only passes if both calls are inside the barrier at the same time.
        barrier = threading.Barrier(2, timeout=2)

        await asyncio.gather(
            m.run_in_thread(barrier.wait), m.run_in_thread(barrier.wait)
        )

    async def test_event_loop_stays_responsive_while_backend_works(self, locked):
        release = threading.Event()
        call = asyncio.create_task(locked.run_in_thread(release.wait, 2))

        # The loop can still run other coroutines while the worker blocks.
        await asyncio.sleep(0)
        assert not call.done()
        release.set()

        assert await call is True

    async def test_lock_serialises_callers(self, locked):
        order: list[str] = []

        async def guarded(tag: str):
            async with locked._lock:
                order.append(f"{tag}-start")
                await locked.run_in_thread(time.sleep, 0.01)
                order.append(f"{tag}-end")

        await asyncio.gather(guarded("a"), guarded("b"))

        assert order == ["a-start", "a-end", "b-start", "b-end"]


# ---------------------------------------------------------------------------
# QueueMixin: publish
# ---------------------------------------------------------------------------


class TestQueueMixinInit:
    def test_default_revision_key(self, queues):
        assert queues.revision_key == "runconf-revision"

    def test_custom_revision_key(self):
        assert QueueMixin(revision_key="x-other").revision_key == "x-other"

    def test_starts_empty(self, queues):
        assert queues._subscribers == set()
        assert queues._pending == []
        assert queues._revision == 0
        assert not queues.quit_requested.is_set()


class TestPublish:
    def test_publish_increments_revision(self, queues):
        queues.publish(**nodes_update())
        queues.publish(**nodes_update())

        assert queues._revision == 2
        assert revisions(queues._pending) == [1, 2]

    def test_publish_builds_state_update(self, queues):
        queues.publish(**snapshot_update())

        (update,) = queues._pending
        assert isinstance(update, StateUpdate)
        assert update.WhichOneof("update") == "snapshot"
        assert update.snapshot.config_open is True

    def test_publish_with_no_payload_is_allowed(self, queues):
        queues.publish()

        (update,) = queues._pending
        assert update.revision == 1
        assert update.WhichOneof("update") is None

    def test_publish_does_not_deliver_until_flush(self, queues):
        q = subscribe(queues)

        queues.publish(**nodes_update())

        assert q.empty()

    def test_publishing_shutdown_does_not_request_quit_until_flush(self, queues):
        queues.publish(**shutdown_update())

        assert not queues.quit_requested.is_set()

    def test_unknown_field_raises(self, queues):
        with pytest.raises(ValueError):
            queues.publish(not_a_field=1)

    @pytest.mark.xfail(
        strict=True,
        reason="Known gap: _revision is bumped before StateUpdate is built, so a "
        "failed publish leaves a hole in the revision sequence.",
    )
    def test_failed_publish_does_not_consume_a_revision(self, queues):
        with pytest.raises(ValueError):
            queues.publish(not_a_field=1)
        queues.publish(**nodes_update())

        assert revisions(queues._pending) == [1]

    def test_publish_from_backend_thread_then_flush_on_loop(self):
        """The intended pattern: publish inside run_in_thread, flush afterwards."""

        class Service(LockedMixin, QueueMixin):
            def __init__(self):
                LockedMixin.__init__(self)
                QueueMixin.__init__(self)

        async def scenario():
            svc = Service()
            try:
                q = subscribe(svc)
                async with svc._lock:
                    await svc.run_in_thread(lambda: svc.publish(**nodes_update()))
                    svc.flush()
                return drain(q)
            finally:
                svc._executor.shutdown(wait=True)

        assert revisions(asyncio.run(scenario())) == [1]


# ---------------------------------------------------------------------------
# QueueMixin: flush
# ---------------------------------------------------------------------------


class TestFlush:
    def test_delivers_pending_updates_in_order(self, queues):
        q = subscribe(queues)
        for _ in range(3):
            queues.publish(**nodes_update())

        queues.flush()

        assert revisions(drain(q)) == [1, 2, 3]

    def test_every_subscriber_gets_the_same_updates(self, queues):
        q1, q2 = subscribe(queues), subscribe(queues)
        queues.publish(**nodes_update())
        queues.publish(**snapshot_update())

        queues.flush()

        assert revisions(drain(q1)) == revisions(drain(q2)) == [1, 2]

    def test_clears_pending(self, queues):
        subscribe(queues)
        queues.publish(**nodes_update())

        queues.flush()

        assert queues._pending == []

    def test_second_flush_does_not_redeliver(self, queues):
        q = subscribe(queues)
        queues.publish(**nodes_update())
        queues.flush()
        drain(q)

        queues.flush()

        assert q.empty()

    def test_revisions_keep_increasing_across_flushes(self, queues):
        q = subscribe(queues)
        queues.publish(**nodes_update())
        queues.flush()
        queues.publish(**nodes_update())
        queues.flush()

        assert revisions(drain(q)) == [1, 2]

    def test_without_subscribers_updates_are_dropped(self, queues):
        queues.publish(**nodes_update())
        queues.flush()
        q = subscribe(queues)

        queues.flush()

        assert q.empty()
        assert queues._pending == []

    def test_late_subscriber_only_gets_later_updates(self, queues):
        early = subscribe(queues)
        queues.publish(**nodes_update())
        queues.flush()

        late = subscribe(queues)
        queues.publish(**nodes_update())
        queues.flush()

        assert revisions(drain(early)) == [1, 2]
        assert revisions(drain(late)) == [2]

    def test_subscribers_keep_their_membership(self, queues):
        q = subscribe(queues)
        queues.publish(**nodes_update())

        queues.flush()

        assert queues._subscribers == {q}

    def test_flush_with_nothing_pending_is_a_no_op(self, queues):
        q = subscribe(queues)

        queues.flush()

        assert q.empty()
        assert not queues.quit_requested.is_set()


# ---------------------------------------------------------------------------
# QueueMixin: slow subscribers
# ---------------------------------------------------------------------------


class TestSlowSubscriber:
    def test_full_queue_is_dropped_and_told_to_stop(self, queues):
        slow = subscribe(queues, maxsize=2)
        for _ in range(3):
            queues.publish(**nodes_update())

        queues.flush()

        assert slow not in queues._subscribers
        # Backlog cleared, only the end-of-stream sentinel left.
        assert drain(slow) == [None]

    def test_dropped_queue_gets_nothing_after_sentinel(self, queues):
        slow = subscribe(queues, maxsize=1)
        for _ in range(4):
            queues.publish(**nodes_update())

        queues.flush()
        queues.publish(**nodes_update())
        queues.flush()

        assert drain(slow) == [None]

    def test_other_subscribers_are_unaffected(self, queues):
        slow = subscribe(queues, maxsize=1)
        fast = subscribe(queues)
        for _ in range(3):
            queues.publish(**nodes_update())

        queues.flush()

        assert queues._subscribers == {fast}
        assert revisions(drain(fast)) == [1, 2, 3]
        assert drain(slow) == [None]

    def test_queue_with_room_is_kept(self, queues):
        q = subscribe(queues, maxsize=3)
        for _ in range(3):
            queues.publish(**nodes_update())

        queues.flush()

        assert q in queues._subscribers
        assert revisions(drain(q)) == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_waiting_consumer_sees_end_of_stream(self, queues):
        slow = subscribe(queues, maxsize=1)
        slow.put_nowait(StateUpdate(revision=0))  # already behind
        queues.publish(**nodes_update())

        queues.flush()

        assert await asyncio.wait_for(slow.get(), timeout=1) is None


# ---------------------------------------------------------------------------
# QueueMixin: shutdown
# ---------------------------------------------------------------------------


class TestShutdown:
    def test_flushing_shutdown_requests_quit(self, queues):
        queues.publish(**shutdown_update())

        queues.flush()

        assert queues.quit_requested.is_set()

    def test_shutdown_is_delivered_to_subscribers(self, queues):
        q = subscribe(queues)
        queues.publish(**shutdown_update())

        queues.flush()

        (update,) = drain(q)
        assert update.WhichOneof("update") == "shutdown"

    def test_shutdown_requests_quit_without_subscribers(self, queues):
        queues.publish(**shutdown_update())

        queues.flush()

        assert queues.quit_requested.is_set()

    @pytest.mark.parametrize("update", [nodes_update, snapshot_update])
    def test_other_updates_do_not_request_quit(self, queues, update):
        subscribe(queues)
        queues.publish(**update())

        queues.flush()

        assert not queues.quit_requested.is_set()

    def test_updates_before_shutdown_are_still_delivered(self, queues):
        q = subscribe(queues)
        queues.publish(**nodes_update())
        queues.publish(**shutdown_update())

        queues.flush()

        updates = drain(q)
        assert [u.WhichOneof("update") for u in updates] == ["nodes", "shutdown"]
        assert queues.quit_requested.is_set()

    @pytest.mark.asyncio
    async def test_quit_waiter_wakes_on_flush(self, queues):
        waiter = asyncio.create_task(queues.quit_requested.wait())
        await asyncio.sleep(0)
        assert not waiter.done()

        queues.publish(**shutdown_update())
        queues.flush()

        await asyncio.wait_for(waiter, timeout=1)


# ---------------------------------------------------------------------------
# Combining the mixins
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Known gap: neither mixin calls super().__init__(), so a class using "
    "both with a plain super().__init__() only initialises the first one.",
)
def test_cooperative_init_sets_up_both_mixins():
    class Service(LockedMixin, QueueMixin):
        def __init__(self):
            super().__init__()

    svc = Service()
    try:
        assert hasattr(svc, "_executor")
        assert hasattr(svc, "_subscribers")
    finally:
        if hasattr(svc, "_executor"):
            svc._executor.shutdown(wait=True)