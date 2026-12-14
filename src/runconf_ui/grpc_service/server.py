"""
Running the gRPC service: on the caller's event loop (``serve_async``), until a
QUIT / CREATE_QUIT command arrives (``run_until_quit``), or on an event loop of its
own in a background thread (``serve``, for the TUI and for tests).
"""

import asyncio
import threading
from collections.abc import Callable

import grpc
from runconfschema import runconf_services_pb2_grpc

from runconf_ui.runconf import RunconfContext

from .runconf_service import RunconfService

DEFAULT_ADDRESS = "[::]:50051"


async def serve_async(
    address: str = DEFAULT_ADDRESS,
    context: RunconfContext | None = None,
    log_to_terminal: bool = True,
) -> tuple[grpc.aio.Server, RunconfService, int]:
    """Start the service on the running event loop.

    :param context: boot with this context straight away (None = wait for a boot RPC)
    :returns: (server, service, bound port). Pass port 0 in ``address`` to pick a free one.
    """
    service = RunconfService(log_to_terminal=log_to_terminal)
    if context is not None:
        await service.start(context)
    server = grpc.aio.server()
    runconf_services_pb2_grpc.add_RunconfServiceServicer_to_server(service, server)
    port = server.add_insecure_port(address)
    await server.start()
    return server, service, port


async def run_until_quit_async(
    address: str = DEFAULT_ADDRESS,
    context: RunconfContext | None = None,
    grace: float = 1.0,
    on_started: Callable[[int], None] | None = None,
) -> None:
    """Serve on the running event loop until a QUIT / CREATE_QUIT command arrives.

    :param on_started: called with the bound port once the server is listening
    """
    server, service, port = await serve_async(address, context)
    try:
        if on_started is not None:
            on_started(port)
        await service.quit_requested.wait()
    finally:
        await server.stop(grace)
        service.close()


def run_until_quit(
    address: str = DEFAULT_ADDRESS,
    context: RunconfContext | None = None,
    grace: float = 1.0,
    on_started: Callable[[int], None] | None = None,
) -> None:
    """Run the server in its own event loop until a QUIT / CREATE_QUIT command arrives."""
    asyncio.run(run_until_quit_async(address, context, grace, on_started))


class BackgroundServer:
    """The server on an event loop of its own in a daemon thread, for callers that
    are not async themselves: tests, and the TUI's in-process server (Textual runs
    its own loop on the main thread).

    ``stop`` mirrors ``grpc.Server.stop``: it returns an event to ``wait()`` on.
    """

    def __init__(
        self, address: str, context: RunconfContext | None, log_to_terminal: bool
    ) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="runconf-grpc-loop", daemon=True
        )
        self._thread.start()
        self._stopped: threading.Event | None = None
        try:
            self.server, self.service, self.port = asyncio.run_coroutine_threadsafe(
                serve_async(address, context, log_to_terminal), self._loop
            ).result()
        except BaseException:
            self._loop.call_soon_threadsafe(self._loop.stop)
            raise

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            self._loop.close()

    def stop(self, grace: float | None) -> threading.Event:
        """Stop the server (and its loop); returns an event set once it has."""
        if self._stopped is not None:
            return self._stopped
        stopped = self._stopped = threading.Event()

        async def shutdown():
            await self.server.stop(grace)
            self.service.close()

        def done(_):
            self._loop.call_soon_threadsafe(self._loop.stop)
            stopped.set()

        asyncio.run_coroutine_threadsafe(shutdown(), self._loop).add_done_callback(done)
        return stopped


def serve(
    address: str = DEFAULT_ADDRESS,
    context: RunconfContext | None = None,
    log_to_terminal: bool = True,
) -> tuple[BackgroundServer, RunconfService, int]:
    """Start the service on a background event loop (see BackgroundServer).

    :param context: boot with this context straight away (None = wait for a boot RPC)
    :returns: (server, service, bound port). Pass port 0 in ``address`` to pick a free one.
    """
    server = BackgroundServer(address, context, log_to_terminal)
    return server, server.service, server.port