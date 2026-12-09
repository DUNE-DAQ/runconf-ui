"""
subscribe RPC: the stream every frontend keeps open to follow the shared state.
"""

import asyncio
from collections.abc import AsyncIterator

import grpc
from runconfschema import subscription_pb2

from runconf_ui.exceptions import RunconfGrpcAbort

from ..service_base import _EXPECTED_ERRORS, RunconfServiceBase

# Updates a subscriber may fall behind by before we drop it. Its stream then
# ends, and a client that resubscribes starts again from a fresh snapshot.
SUBSCRIBER_BUFFER = 256


class SubscriptionHandlers(RunconfServiceBase):
    """Stream the shared state to each frontend."""

    async def subscribe(
        self,
        request: subscription_pb2.RequestSubscribe,
        context: grpc.aio.ServicerContext,
    ) -> AsyncIterator[subscription_pb2.StateUpdate]:
        """A snapshot of the shared state, then every change until the server stops.

        Streaming, so not run through rpc_scope: the lock is only held while the
        snapshot is taken and the queue registered, never while streaming.
        """
        queue: asyncio.Queue[subscription_pb2.StateUpdate | None] = asyncio.Queue(
            SUBSCRIBER_BUFFER
        )
        abort: RunconfGrpcAbort | None = None
        async with self._lock:
            try:
                self._check_booted()
                state = await self.run_in_thread(self._server_state)
            except RunconfGrpcAbort as e:
                abort = e
            except _EXPECTED_ERRORS as e:
                abort = RunconfGrpcAbort(
                    grpc.StatusCode.INTERNAL, f"Cannot read server state: {e}"
                )
            else:
                # Registered under the lock, so no change slips between snapshot and queue
                first = subscription_pb2.StateUpdate(
                    revision=self._revision, snapshot=state
                )
                self._subscribers.add(queue)
        if abort is not None:
            await context.abort(abort.code, abort.details)
            return

        try:
            yield first
            # None: dropped for falling too far behind (see QueueMixin.flush)
            while (update := await queue.get()) is not None:
                yield update
                if update.HasField("shutdown"):
                    return
        finally:
            self._subscribers.discard(queue)