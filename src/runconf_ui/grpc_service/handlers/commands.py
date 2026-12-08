"""
runconf_command RPC: quit, help, create.
"""

import grpc
from runconfschema import main_controls_pb2

from ..rpc_scope import rpc_scope
from ..service_base import RunconfServiceBase


class CommandHandlers(RunconfServiceBase):
    """Top-level commands (quit, help, create)."""

    async def runconf_command(
        self,
        request: main_controls_pb2.RunconfCommandRequest,
        context: grpc.aio.ServicerContext,
    ) -> main_controls_pb2.RunconfCommandResponse:
        """Executes a command (quit, help, create) in the Runconf service based on the provided request."""
        async with rpc_scope(self, context):
            return await self.run_in_thread(self._runconf_command, request)

    def _runconf_command(
        self, request: main_controls_pb2.RunconfCommandRequest
    ) -> main_controls_pb2.RunconfCommandResponse:
        raise NotImplementedError  # TODO
