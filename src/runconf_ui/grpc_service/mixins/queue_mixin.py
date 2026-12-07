'''
Mixing gRPC service for object with publishable state and subscription streams
'''
import asyncio

from runconfschema.subscription_pb2 import StateUpdate


class QueueMixin:
    """Mixin for gRPC services that manage a queue of publishable state and subscription streams."""
    
    def __init__(self, revision_key: str = "runconf-revision"):
        self._subscribers: set[asyncio.Queue[StateUpdate | None]] = set()
        self._revision = 0
        self._pending: list[StateUpdate] = []  # published by the current call
        self.quit_requested = asyncio.Event()
        self.revision_key = revision_key

    def publish(self, **update) -> None:
        """Queue an update for every subscriber (sent once the current call is done).
        Safe from the backend thread: the caller holds the service lock."""
        self._revision += 1
        self._pending.append(StateUpdate(revision=self._revision, **update))
        
    def flush(self) -> None:
        """Hand the current call's updates to the subscribers (on the event loop)."""
        pending, self._pending = self._pending, []
        for update in pending:
            for queue in list(self._subscribers):
                try:
                    queue.put_nowait(update)
                except asyncio.QueueFull:
                    # Too far behind: end its stream rather than let it miss updates
                    self._subscribers.discard(queue)
                    while not queue.empty():
                        queue.get_nowait()
                    queue.put_nowait(None)
            if update.HasField("shutdown"):
                self.quit_requested.set()