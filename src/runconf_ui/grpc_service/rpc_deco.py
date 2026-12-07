"""
Decorator that turns a blocking ``method(self, request)`` into an async gRPC handler.

Works with any servicer that inherits from both LockedMixin and QueueMixin.
"""

import asyncio
import functools
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

from grpc import aio

from runconf_ui.exceptions import RunconfGrpcAbort

from .mixins import LockedMixin, QueueMixin


class RpcService(Protocol):
    """What @rpc needs from a servicer: what LockedMixin + QueueMixin provide."""

    _lock: asyncio.Lock
    _revision: int
    revision_key: str

    async def run_in_thread(self, fn: Callable, *args) -> Any: ...

    def flush(self) -> None: ...


S = TypeVar("S", bound=RpcService)
ReqT = TypeVar("ReqT")
RepT = TypeVar("RepT")

# A guard checks the service is in a state that allows the call, and raises
# RunconfGrpcAbort (e.g. FAILED_PRECONDITION) if not. It runs on the backend
# thread under the service lock, just before the method.
Guard = Callable[[Any], None]


def rpc(
    guard: Guard | None = None,
) -> Callable[
    [Callable[[S, ReqT], RepT]],
    Callable[[S, ReqT, aio.ServicerContext], Awaitable[RepT]],
]:
    """Turn a synchronous ``method(self, request)`` into an async gRPC handler.

    The backend is blocking and not thread-safe, so every call holds the service
    lock and runs on the backend thread, keeping the event loop free to serve
    the subscription streams meanwhile. Updates the method publishes are handed
    to subscribers before the reply goes out, and the resulting revision is sent
    in the trailing metadata under the service's ``revision_key``.

    A RunconfGrpcAbort raised by the guard or the method aborts the call with its
    code and details. Any other exception propagates (gRPC reports UNKNOWN).

    :param guard: Optional ``guard(service)`` precondition, e.g. from an FSM.
                    allows for guarding unbooted backends or unopened configs
    """

    def decorate(
        method: Callable[[S, ReqT], RepT],
    ) -> Callable[[S, ReqT, aio.ServicerContext], Awaitable[RepT]]:
        @functools.wraps(method)
        async def handler(self: S, request: ReqT, context: aio.ServicerContext) -> RepT:
            if not (isinstance(self, LockedMixin) and isinstance(self, QueueMixin)):
                raise TypeError(
                    f"@rpc needs a service inheriting LockedMixin and QueueMixin, "
                    f"got {type(self).__name__}"
                )

            def call() -> RepT:
                if guard is not None:
                    guard(self)
                return method(self, request)

            abort: RunconfGrpcAbort | None = None
            async with self._lock:
                work = asyncio.ensure_future(self.run_in_thread(call))
                try:
                    reply = await asyncio.shield(work)
                except RunconfGrpcAbort as e:
                    abort = e
                except asyncio.CancelledError:
                    # The client went away, but the backend thread can't be
                    # stopped: keep the lock until it has finished.
                    await asyncio.wait([work])
                    if not work.cancelled():
                        work.exception()  # mark any error as retrieved
                    raise
                finally:
                    self.flush()
                    metadata = ((self.revision_key, str(self._revision)),)
                    context.set_trailing_metadata(metadata)

            if abort is not None:
                await context.abort(abort.code, abort.details, metadata)
                raise AssertionError("context.abort() returned")  # pragma: no cover
            return reply

        return handler

    return decorate