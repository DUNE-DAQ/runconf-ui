"""
runconf_command RPC: quit, help, create.
"""

import grpc
from google.protobuf.wrappers_pb2 import StringValue

from runconfschema import main_controls_pb2
from runconfschema.main_controls_pb2 import RunconfCommand
from runconfschema.configuration_access_pb2 import ConfigurationOutcome

from runconf_ui.exceptions import RunconfGrpcAbort
from ..rpc_scope import rpc_scope
from ..grpc_helpers import runconf_command_response
from ..service_base import RunconfServiceBase, _EXPECTED_ERRORS, _NOT_BOOTED
from ..status_response import fail, ok



HELP_TEXT = """runconf-ui gRPC service
  0. boot               - (once, by the launcher) boot the backend with the shared context
  1. subscribe          - (each frontend) snapshot of the shared state, then every
                           change any frontend makes (initialise: just the dropdowns)
  2. select_dropdown    - pick 'version', then 'session'
  3. open_configuration - load the selected session, returns the node trees
  4. get/set_node_state - inspect or change toggles and adjustable values
  5. get_node_groups / get_configuration_info - full state for drawing
  runconf_command: QUIT (no save), CREATE_QUIT (save then quit), RESET, HELP
"""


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
        cmd = request.command

        # Commands that do not need a backend
        if cmd == RunconfCommand.QUIT:
            reply = runconf_command_response(cmd, ok("Shutting down without saving"))
            self.publish(shutdown=reply)
            return reply
        if cmd == RunconfCommand.HELP:
            return runconf_command_response(cmd, ok("Help"), StringValue(value=HELP_TEXT))

        if cmd not in (RunconfCommand.CREATE_QUIT, RunconfCommand.RESET):
            raise RunconfGrpcAbort(grpc.StatusCode.INVALID_ARGUMENT, f"Unknown command {cmd}")
        if self.runconf is None:
            raise RunconfGrpcAbort(grpc.StatusCode.FAILED_PRECONDITION, _NOT_BOOTED)

        try:
            if cmd == RunconfCommand.CREATE_QUIT:
                if self.runconf.configuration is None:
                    raise ValueError("No configuration open; nothing to create")
                self.runconf.save_config()
                reply = runconf_command_response(
                    cmd,
                    ok("Configuration saved; shutting down"),
                    # Absolute: the frontend may run in another directory, and
                    # a relative path would be resolved against its cwd
                    StringValue(value=str(self.runconf.final_save_path.absolute())),
                )
                self.publish(shutdown=reply)
                return reply
            # RESET
            self.runconf.open_selected_session()
            state = self._server_state()
            self.publish(snapshot=state)
            return runconf_command_response(
                cmd, ok("Reset"), ConfigurationOutcome(groups=state.groups)
            )
        except _EXPECTED_ERRORS as e:
            return runconf_command_response(cmd, fail(f"{RunconfCommand.Name(cmd)} failed", e))
