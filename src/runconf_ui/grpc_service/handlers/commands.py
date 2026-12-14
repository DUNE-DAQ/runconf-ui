"""
runconf_command RPC: QUIT, HELP, CREATE_QUIT and RESET.
"""

import grpc
from google.protobuf.message import Message
from google.protobuf.wrappers_pb2 import StringValue
from runconfschema import main_controls_pb2
from runconfschema.common_pb2 import Response
from runconfschema.configuration_access_pb2 import ConfigurationOutcome
from runconfschema.main_controls_pb2 import RunconfCommand, RunconfCommandResponse

from runconf_ui.exceptions import RunconfGrpcAbort

from ..rpc_scope import rpc_scope
from ..service_base import _EXPECTED_ERRORS, RunconfServiceBase
from ..status_response import fail, ok

# Shown by HELP. Keep in step with the RPCs that are implemented.
HELP_TEXT = """runconf-ui gRPC service
  boot                  - (once, by the launcher) boot the backend with the shared context
  subscribe             - (each frontend) a snapshot of the shared state, then every change
  initialise            - the dropdowns and their initial values
  select_dropdown       - pick 'version', then 'session'
  open_configuration    - load the selected session; returns the node trees
  get/set_node_state    - inspect or change toggles and adjustable values
  reset_node_state      - drop unsaved changes (reopen the selected session)
  get_node_groups       - every group with all its nodes (toggles, then adjustable)
  get_configuration_info - what is open: version, files, session and object tree
  runconf_command:
    QUIT                - shut down without saving
    CREATE_QUIT         - save the open configuration, then shut down
    RESET               - as reset_node_state
    HELP                - this text
"""


def command_response(
    cmd: int, response: Response, details: Message | None = None
) -> RunconfCommandResponse:
    """Reply to ``cmd``, with ``details`` packed into the Any field when given."""
    out = RunconfCommandResponse(command=cmd, response=response)
    if details is not None:
        out.details.Pack(details)
    return out


class CommandHandlers(RunconfServiceBase):
    """Top-level commands: QUIT, HELP, CREATE_QUIT and RESET."""

    async def runconf_command(
        self,
        request: main_controls_pb2.RunconfCommandRequest,
        context: grpc.aio.ServicerContext,
    ) -> RunconfCommandResponse:
        """Run one command. QUIT and HELP need no backend; the others do."""
        cmd = request.command
        async with rpc_scope(self, context):
            if cmd == RunconfCommand.QUIT:
                return self._quit()
            if cmd == RunconfCommand.HELP:
                return command_response(cmd, ok("Help"), StringValue(value=HELP_TEXT))
            if cmd == RunconfCommand.CREATE_QUIT:
                self._check_booted()
                return await self.run_in_thread(self._create_quit)
            if cmd == RunconfCommand.RESET:
                self._check_config_open()
                return await self.run_in_thread(self._reset_command)
            raise RunconfGrpcAbort(
                grpc.StatusCode.INVALID_ARGUMENT, f"Unknown command {cmd}"
            )

    def _quit(self) -> RunconfCommandResponse:
        reply = command_response(
            RunconfCommand.QUIT, ok("Shutting down without saving")
        )
        self.publish(shutdown=reply)
        return reply

    def _create_quit(self) -> RunconfCommandResponse:
        cmd = RunconfCommand.CREATE_QUIT
        if self.runconf.configuration is None:
            return command_response(
                cmd, fail("No configuration open; nothing to create")
            )
        try:
            self.runconf.save_config()
            # Absolute: the frontend may run in another directory, and
            # a relative path would be resolved against its cwd
            saved_to = str(self.runconf.final_save_path.absolute())
        except _EXPECTED_ERRORS as e:
            return command_response(cmd, fail("CREATE_QUIT failed", e))
        reply = command_response(
            cmd, ok("Configuration saved; shutting down"), StringValue(value=saved_to)
        )
        self.publish(shutdown=reply)
        return reply

    def _reset_command(self) -> RunconfCommandResponse:
        cmd = RunconfCommand.RESET
        try:
            state = self._reset()
        except _EXPECTED_ERRORS as e:
            return command_response(cmd, fail("RESET failed", e))
        return command_response(
            cmd, ok("Reset"), ConfigurationOutcome(groups=state.groups)
        )