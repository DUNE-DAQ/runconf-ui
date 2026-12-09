"""
Choosing and opening a configuration: dropdowns, open_configuration, configuration info.
"""

import grpc
from runconfschema import common_pb2, configuration_access_pb2

from ..grpc_helpers import config_items_to_rpc
from ..rpc_scope import rpc_scope
from ..service_base import _EXPECTED_ERRORS, RunconfServiceBase
from ..status_response import fail, ok


class ConfigurationHandlers(RunconfServiceBase):
    """Pick a version and session, open it, and describe what is open."""

    async def select_dropdown(
        self,
        request: configuration_access_pb2.DropDownSelection,
        context: grpc.aio.ServicerContext,
    ) -> configuration_access_pb2.DropDownUpdate:
        """Handles dropdown selection requests."""
        async with rpc_scope(self, context):
            self._check_booted()
            return await self.run_in_thread(self._select_dropdown, request)

    def _select_dropdown(
        self, request: configuration_access_pb2.DropDownSelection
    ) -> configuration_access_pb2.DropDownUpdate:
        key = request.key.lower()
        resets: list[str] = []
        try:
            if key == "version":
                self.runconf.set_daq_version(self._choice(key, request.value))
                # The old session belongs to the old version; every frontend resets it
                self.runconf.set_daq_session(None)
                resets = ["session"]
            elif key == "session":
                self.runconf.set_daq_session(self._choice(key, request.value))
            else:
                raise KeyError(f"Unknown dropdown {request.key!r}")
            response = ok(f"Set {key} to {request.value}")
        except _EXPECTED_ERRORS as e:
            response = fail(f"Failed to set {key}", e)

        try:
            update = self._dropdowns()
            if response.outcome == common_pb2.OutcomeFlag.SUCCESS:
                self.publish(snapshot=self._server_state())
        except _EXPECTED_ERRORS as e:
            return configuration_access_pb2.DropDownUpdate(
                response=fail("Failed to list dropdown values", e)
            )
        return configuration_access_pb2.DropDownUpdate(
            response=response, update=update, resets=resets
        )

    async def open_configuration(
        self, request: configuration_access_pb2.Open, context: grpc.aio.ServicerContext
    ) -> configuration_access_pb2.ConfigurationOutcome:
        """Opens a configuration based on the provided request."""
        async with rpc_scope(self, context):
            self._check_booted()
            return await self.run_in_thread(self._open_configuration, request)

    def _open_configuration(
        self, request: configuration_access_pb2.Open
    ) -> configuration_access_pb2.ConfigurationOutcome:
        try:
            self.runconf.open_selected_session()
            state = self._server_state()
        except _EXPECTED_ERRORS as e:
            return configuration_access_pb2.ConfigurationOutcome(
                response=fail("Failed to open configuration", e)
            )
        self.publish(snapshot=state)
        return configuration_access_pb2.ConfigurationOutcome(
            response=ok("Opened configuration"), groups=state.groups
        )

    async def get_configuration_info(
        self,
        request: configuration_access_pb2.RequestConfigurationInfo,
        context: grpc.aio.ServicerContext,
    ) -> configuration_access_pb2.ConfigurationInfo:
        """Summary of what is open: version, files, session and its object tree."""
        async with rpc_scope(self, context):
            self._check_booted()
            return await self.run_in_thread(self._get_configuration_info, request)

    def _get_configuration_info(
        self, request: configuration_access_pb2.RequestConfigurationInfo
    ) -> configuration_access_pb2.ConfigurationInfo:
        out = configuration_access_pb2.ConfigurationInfo(
            response=ok("Configuration info"),
            config_open=self.runconf.configuration is not None,
            apparatus=self.runconf.apparatus,
        )
        # Set once a configuration has been opened; the fields stay unset until then
        info = self.runconf.config_info
        if info is not None:
            for name in ("daq_version", "config_file", "current_file", "session_name"):
                value = getattr(info, name)
                if value is not None:
                    setattr(out, name, str(value))
        try:
            out.config_tree.extend(config_items_to_rpc(self.runconf.get_config_tree_items()))
        except _EXPECTED_ERRORS as e:
            return configuration_access_pb2.ConfigurationInfo(
                response=fail("Failed to read configuration", e)
            )
        return out