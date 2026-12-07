
import asyncio
import functools
from collections.abc import Callable
from concurrent import futures


class LockedMixin:
    """
    Mixin class to provide a lock for thread-safe operations in the RunconfService.
    """
    def __init__(self, thread_name_prefix: str = "runconf-backend", max_workers: int = 1):
        
        self._lock = asyncio.Lock()  # Lock for thread-safe operations
        self._executor = futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=thread_name_prefix
        )

    async def run_in_thread(self, fn: Callable, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, functools.partial(fn, *args))
    