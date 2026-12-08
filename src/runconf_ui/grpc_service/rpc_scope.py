"""
The lock / flush / abort bookkeeping every unary RPC needs, as an ``async with``.

Works with any servicer that inherits from both LockedMixin and QueueMixin.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from grpc import aio

from runconf_ui.exceptions import RunconfGrpcAbort

from .mixins import LockedMixin, QueueMixin


@asynccontextmanager
async def rpc_scope(
    service, context: aio.ServicerContext
) -> AsyncGenerator[None, None]:
    """Run the body of one RPC under the service lock.

    The backend is blocking and not thread-safe, so the body holds the lock while
    it checks the service state and runs its backend work (``run_in_thread``).
    On the way out, whatever the body published is handed to subscribers and the
    resulting revision is sent in the trailing metadata under ``revision_key``.

    A RunconfGrpcAbort raised in the body aborts the call with its code and
    details, once the lock has been released. Other exceptions propagate (gRPC
    reports UNKNOWN).
    """
    if not (isinstance(service, LockedMixin) and isinstance(service, QueueMixin)):
        raise TypeError(
            f"rpc_scope needs a service inheriting LockedMixin and QueueMixin, "
            f"got {type(service).__name__}"
        )

    abort: RunconfGrpcAbort | None = None
    async with service._lock:
        try:
            yield
        except RunconfGrpcAbort as e:
            abort = e
        finally:
            service.flush()
            metadata = ((service.revision_key, str(service._revision)),)
            context.set_trailing_metadata(metadata)

    if abort is not None:
        await context.abort(abort.code, abort.details, metadata)
