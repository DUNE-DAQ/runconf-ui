"""Mixin giving a gRPC service its lock and single backend thread."""

import asyncio
import functools
from collections.abc import Callable
from concurrent import futures


class LockedMixin:
    """
    Mixin class to provide a lock for thread-safe operations in the RunconfService.
    """

    def __init__(
        self, thread_name_prefix: str = "runconf-backend", max_workers: int = 1
    ):

        self._lock = asyncio.Lock()  # Lock for thread-safe operations
        self._executor = futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=thread_name_prefix
        )

    async def run_in_thread(self, fn: Callable, *args):
        """Run ``fn(*args)`` on the backend thread and return its result.

        If the caller is cancelled (e.g. the client went away) the thread can't be
        stopped, so this still waits for ``fn`` to finish before re-raising: a
        caller holding the service lock keeps it until the backend is idle again.
        """
        loop = asyncio.get_running_loop()
        work = loop.run_in_executor(self._executor, functools.partial(fn, *args))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.wait([work])
            if not work.cancelled():
                work.exception()  # mark any error as retrieved
            raise

    def close(self) -> None:
        """Release the backend thread. Call once the server has stopped."""
        self._executor.shutdown(wait=False, cancel_futures=True)