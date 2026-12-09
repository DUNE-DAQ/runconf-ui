"""
Tests for rpc_scope (runconf_ui.grpc_service.rpc_scope).

A small servicer built from LockedMixin + QueueMixin stands in for
RunconfService, with a toy FSM checked inside the scope. Its handlers are written
the same way as RunconfService's. Unit tests drive them with a fake
ServicerContext; the last section runs them behind a real grpc.aio server.
No conffwk dependency and no fixtures from conftest.py.
"""

import asyncio
import threading
from enum import Enum, auto

import grpc
import pytest
import pytest_asyncio
from grpc import aio
from runconfschema.state_pb2 import ResponseNodeStatus
from runconfschema.subscription_pb2 import StateUpdate

from runconf_ui.exceptions import RunconfGrpcAbort
from runconf_ui.grpc_service.mixins import LockedMixin, QueueMixin
from runconf_ui.grpc_service.rpc_scope import rpc_scope

pytestmark = pytest.mark.asyncio

DEFAULT_KEY = "runconf-revision"

# ---------------------------------------------------------------------------
# Toy FSM + servicer
# ---------------------------------------------------------------------------


class Phase(Enum):
    NEW = auto()
    BOOTED = auto()
    OPEN = auto()


def check(service, *phases: Phase) -> None:
    """Toy state check, as RunconfService._require: refuse unless in ``phases``."""
    service.check_calls.append(service._lock.locked())
    if service.phase not in phases:
        raise RunconfGrpcAbort(
            grpc.StatusCode.FAILED_PRECONDITION,
            f"not allowed in {service.phase.name}",
        )


class Service(LockedMixin, QueueMixin):
    def __init__(self, revision_key: str = DEFAULT_KEY):
        LockedMixin.__init__(self)
        QueueMixin.__init__(self, revision_key=revision_key)
        self.phase = Phase.NEW
        self.check_calls: list[bool] = []  # lock held at each check?
        self.release = threading.Event()  # used by `block`
        self.started = threading.Event()

    async def echo(self, request, context):
        async with rpc_scope(self, context):
            return await self.run_in_thread(lambda: request)

    async def thread_name(self, request, context):
        async with rpc_scope(self, context):
            return await self.run_in_thread(lambda: threading.current_thread().name)

    async def boot(self, request, context):
        async with rpc_scope(self, context):
            check(self, Phase.NEW)
            return await self.run_in_thread(self._boot)

    def _boot(self):
        self.phase = Phase.BOOTED
        self.publish(nodes=ResponseNodeStatus())
        return "booted"

    async def open(self, request, context):
        async with rpc_scope(self, context):
            check(self, Phase.BOOTED, Phase.OPEN)
            return await self.run_in_thread(self._open)

    def _open(self):
        self.phase = Phase.OPEN
        self.publish(nodes=ResponseNodeStatus())
        return "opened"

    async def publish_twice(self, request, context):
        async with rpc_scope(self, context):
            return await self.run_in_thread(self._publish_twice, request)

    def _publish_twice(self, request):
        self.publish(nodes=ResponseNodeStatus())
        self.publish(nodes=ResponseNodeStatus())
        return request

    async def publish_then_abort(self, request, context):
        async with rpc_scope(self, context):
            return await self.run_in_thread(self._publish_then_abort)

    def _publish_then_abort(self):
        self.publish(nodes=ResponseNodeStatus())
        raise RunconfGrpcAbort(grpc.StatusCode.INVALID_ARGUMENT, "bad request")

    async def publish_then_crash(self, request, context):
        async with rpc_scope(self, context):
            return await self.run_in_thread(self._publish_then_crash)

    def _publish_then_crash(self):
        self.publish(nodes=ResponseNodeStatus())
        raise RuntimeError("kaboom")

    async def block(self, request, context):
        async with rpc_scope(self, context):
            return await self.run_in_thread(self._block, request)

    def _block(self, request):
        self.started.set()
        self.release.wait(5)
        self.publish(nodes=ResponseNodeStatus())
        return request


class Aborted(Exception):
    """What a real aio ServicerContext.abort() raises (grpc's AbortError)."""


class FakeContext:
    """Records what the handler does to the ServicerContext."""

    def __init__(self, service: Service | None = None):
        self.service = service
        self.trailing_metadata = None
        self.aborted = None
        self.lock_held_at_abort = None

    def set_trailing_metadata(self, metadata):
        self.trailing_metadata = tuple(metadata)

    async def abort(self, code, details="", trailing_metadata=()):
        self.aborted = (code, details, tuple(trailing_metadata))
        if self.service is not None:
            self.lock_held_at_abort = self.service._lock.locked()
        raise Aborted(details)


@pytest.fixture
def service():
    svc = Service()
    yield svc
    svc.release.set()
    svc._executor.shutdown(wait=True)


@pytest.fixture
def ctx(service):
    return FakeContext(service)


def subscribe(service: Service) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue()
    service._subscribers.add(q)
    return q


def drain(q: asyncio.Queue) -> list:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def revision_md(revision: int) -> tuple:
    return ((DEFAULT_KEY, str(revision)),)


# ---------------------------------------------------------------------------
# Successful calls
# ---------------------------------------------------------------------------


class TestSuccess:
    async def test_returns_method_reply(self, service, ctx):
        assert await service.echo("hello", ctx) == "hello"

    async def test_method_runs_on_backend_thread(self, service, ctx):
        name = await service.thread_name(None, ctx)

        assert name.startswith("runconf-backend")
        assert name != threading.current_thread().name

    async def test_revision_sent_in_trailing_metadata(self, service, ctx):
        await service.echo("x", ctx)

        assert ctx.trailing_metadata == revision_md(0)

    async def test_uses_the_service_revision_key(self):
        svc = Service(revision_key="x-my-revision")
        ctx = FakeContext(svc)
        try:
            await svc.publish_twice("x", ctx)
        finally:
            svc._executor.shutdown(wait=True)

        assert ctx.trailing_metadata == (("x-my-revision", "2"),)

    async def test_revision_reflects_published_updates(self, service, ctx):
        await service.publish_twice("x", ctx)

        assert ctx.trailing_metadata == revision_md(2)

    async def test_updates_reach_subscribers_before_reply(self, service, ctx):
        q = subscribe(service)

        await service.publish_twice("x", ctx)

        # Already in the queue by the time the handler has returned.
        assert [u.revision for u in drain(q)] == [1, 2]
        assert service._pending == []

    async def test_lock_released_after_call(self, service, ctx):
        await service.echo("x", ctx)

        assert not service._lock.locked()

    async def test_does_not_abort(self, service, ctx):
        await service.echo("x", ctx)

        assert ctx.aborted is None


# ---------------------------------------------------------------------------
# State checks (FSM)
# ---------------------------------------------------------------------------


class TestStateCheck:
    async def test_check_allows_call_in_right_state(self, service, ctx):
        assert await service.boot(None, ctx) == "booted"
        assert service.phase is Phase.BOOTED

    async def test_check_runs_under_the_lock(self, service, ctx):
        await service.boot(None, ctx)

        assert service.check_calls == [True]

    async def test_check_refusal_aborts_with_its_code_and_details(self, service, ctx):
        with pytest.raises(Aborted):
            await service.open(None, ctx)

        code, details, metadata = ctx.aborted
        assert code == grpc.StatusCode.FAILED_PRECONDITION
        assert details == "not allowed in NEW"
        assert metadata == revision_md(0)

    async def test_check_refusal_skips_method(self, service, ctx):
        with pytest.raises(Aborted):
            await service.open(None, ctx)

        assert service.phase is Phase.NEW

    async def test_check_sees_state_from_previous_call(self, service, ctx):
        await service.boot(None, ctx)
        assert await service.open(None, FakeContext()) == "opened"

        with pytest.raises(Aborted):
            await service.boot(None, FakeContext())

    async def test_unchecked_method_runs_in_any_state(self, service, ctx):
        service.phase = Phase.OPEN

        assert await service.echo("x", ctx) == "x"
        assert service.check_calls == []


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


class TestFailures:
    async def test_method_abort_is_forwarded(self, service, ctx):
        with pytest.raises(Aborted, match="bad request"):
            await service.publish_then_abort(None, ctx)

        code, details, _ = ctx.aborted
        assert code == grpc.StatusCode.INVALID_ARGUMENT
        assert details == "bad request"

    async def test_updates_published_before_abort_are_still_sent(self, service, ctx):
        q = subscribe(service)

        with pytest.raises(Aborted):
            await service.publish_then_abort(None, ctx)

        assert [u.revision for u in drain(q)] == [1]
        _, _, metadata = ctx.aborted
        assert metadata == revision_md(1)

    async def test_abort_uses_the_service_revision_key(self):
        svc = Service(revision_key="x-my-revision")
        ctx = FakeContext(svc)
        try:
            with pytest.raises(Aborted):
                await svc.publish_then_abort(None, ctx)
        finally:
            svc._executor.shutdown(wait=True)

        _, _, metadata = ctx.aborted
        assert metadata == (("x-my-revision", "1"),)

    async def test_abort_happens_after_lock_is_released(self, service, ctx):
        with pytest.raises(Aborted):
            await service.publish_then_abort(None, ctx)

        assert ctx.lock_held_at_abort is False

    async def test_unexpected_error_propagates_unchanged(self, service, ctx):
        with pytest.raises(RuntimeError, match="kaboom"):
            await service.publish_then_crash(None, ctx)

        assert ctx.aborted is None

    async def test_unexpected_error_still_flushes_and_unlocks(self, service, ctx):
        q = subscribe(service)

        with pytest.raises(RuntimeError):
            await service.publish_then_crash(None, ctx)

        assert [u.revision for u in drain(q)] == [1]
        assert ctx.trailing_metadata == revision_md(1)
        assert not service._lock.locked()

    async def test_service_can_be_used_after_a_failure(self, service, ctx):
        with pytest.raises(RuntimeError):
            await service.publish_then_crash(None, ctx)

        assert await service.echo("again", FakeContext()) == "again"

    async def test_requires_both_mixins(self):
        class OnlyLocked(LockedMixin):
            async def echo(self, request, context):
                async with rpc_scope(self, context):
                    return request

        svc = OnlyLocked()
        try:
            with pytest.raises(TypeError, match="LockedMixin and QueueMixin"):
                await svc.echo("x", FakeContext())
        finally:
            svc._executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# Locking and cancellation
# ---------------------------------------------------------------------------


class TestConcurrency:
    async def test_calls_are_serialised(self, service):
        first = asyncio.create_task(service.block("first", FakeContext()))
        await asyncio.to_thread(service.started.wait, 2)
        second = asyncio.create_task(service.echo("second", FakeContext()))
        await asyncio.sleep(0.05)

        assert service._lock.locked()
        assert not second.done()  # waiting for the lock

        service.release.set()
        assert await first == "first"
        assert await second == "second"

    async def test_event_loop_free_while_backend_busy(self, service):
        call = asyncio.create_task(service.block("x", FakeContext()))
        await asyncio.to_thread(service.started.wait, 2)

        # Other coroutines (e.g. subscription streams) still get to run.
        assert await asyncio.wait_for(asyncio.sleep(0, "ran"), timeout=1) == "ran"

        service.release.set()
        await call

    async def test_cancelled_call_keeps_lock_until_backend_finishes(self, service):
        q = subscribe(service)
        call = asyncio.create_task(service.block("x", FakeContext()))
        await asyncio.to_thread(service.started.wait, 2)

        call.cancel()
        await asyncio.sleep(0.05)
        assert service._lock.locked()  # backend thread still running

        service.release.set()
        with pytest.raises(asyncio.CancelledError):
            await call

        assert not service._lock.locked()
        assert [u.revision for u in drain(q)] == [1]

    async def test_next_call_runs_after_cancelled_one_finishes(self, service):
        call = asyncio.create_task(service.block("x", FakeContext()))
        await asyncio.to_thread(service.started.wait, 2)
        call.cancel()
        nxt = asyncio.create_task(service.publish_twice("y", FakeContext()))
        await asyncio.sleep(0.05)

        assert not nxt.done()

        service.release.set()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert await nxt == "y"
        assert service._revision == 3


# ---------------------------------------------------------------------------
# Behind a real grpc.aio server
# ---------------------------------------------------------------------------


def _handler(fn):
    return grpc.unary_unary_rpc_method_handler(
        fn,
        request_deserializer=StateUpdate.FromString,
        response_serializer=StateUpdate.SerializeToString,
    )


class WireService(LockedMixin, QueueMixin):
    """Same idea as Service, but speaking protobuf on both ends."""

    def __init__(self, revision_key: str = DEFAULT_KEY):
        LockedMixin.__init__(self)
        QueueMixin.__init__(self, revision_key=revision_key)
        self.phase = Phase.NEW
        self.check_calls: list[bool] = []

    async def echo(self, request, context):
        async with rpc_scope(self, context):
            return await self.run_in_thread(lambda: request)

    async def boot(self, request, context):
        async with rpc_scope(self, context):
            check(self, Phase.NEW)
            return await self.run_in_thread(self._boot)

    def _boot(self):
        self.phase = Phase.BOOTED
        self.publish(nodes=ResponseNodeStatus())
        return StateUpdate(revision=self._revision)


@pytest_asyncio.fixture
async def wire(request):
    svc = WireService(revision_key=getattr(request, "param", DEFAULT_KEY))
    server = aio.server()
    server.add_generic_rpc_handlers(
        (
            grpc.method_handlers_generic_handler(
                "test.Wire", {"Echo": _handler(svc.echo), "Boot": _handler(svc.boot)}
            ),
        )
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = aio.insecure_channel(f"127.0.0.1:{port}")

    def stub(name):
        return channel.unary_unary(
            f"/test.Wire/{name}",
            request_serializer=StateUpdate.SerializeToString,
            response_deserializer=StateUpdate.FromString,
        )

    yield stub
    await channel.close()
    await server.stop(None)
    svc._executor.shutdown(wait=True)


def as_dict(metadata) -> dict:
    # Built from the (key, value) pairs: older grpc.aio.Metadata is a Mapping whose
    # iteration yields pairs, so dict(metadata) would look the pairs up as keys.
    return {key: value for key, value in metadata}


def revision_of(metadata, key: str = DEFAULT_KEY) -> str:
    return as_dict(metadata)[key]


class TestOverTheWire:
    async def test_reply_and_revision_metadata(self, wire):
        call = wire("Echo")(StateUpdate(revision=7))

        assert (await call).revision == 7
        assert revision_of(await call.trailing_metadata()) == "0"

    async def test_checked_call_updates_revision(self, wire):
        call = wire("Boot")(StateUpdate())

        assert (await call).revision == 1
        assert revision_of(await call.trailing_metadata()) == "1"

    async def test_check_refusal_reaches_client(self, wire):
        await wire("Boot")(StateUpdate())

        with pytest.raises(aio.AioRpcError) as exc:
            await wire("Boot")(StateUpdate())

        assert exc.value.code() == grpc.StatusCode.FAILED_PRECONDITION
        assert exc.value.details() == "not allowed in BOOTED"
        assert revision_of(exc.value.trailing_metadata()) == "1"

    @pytest.mark.parametrize("wire", ["x-custom-revision"], indirect=True)
    async def test_custom_revision_key_reaches_client(self, wire):
        call = wire("Boot")(StateUpdate())
        await call

        metadata = await call.trailing_metadata()
        assert revision_of(metadata, "x-custom-revision") == "1"
        assert DEFAULT_KEY not in as_dict(metadata)
