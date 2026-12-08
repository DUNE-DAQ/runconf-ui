'''
Runconf gRPC service implementation. Stub can be found in https://github.com/DUNE-DAQ/runconfschema
'''

from enum import Enum, auto
from pathlib import Path

import grpc

# Schema imports
from runconfschema import (
    bootstrap_pb2,
    common_pb2,
    configuration_access_pb2,
    main_controls_pb2,
    runconf_services_pb2_grpc,
    state_pb2,
    subscription_pb2,
)

from runconf_ui.exceptions import RunconfGrpcAbort, RunconfUIException
from runconf_ui.grpc_service.status_response import fail, ok
from runconf_ui.runconf import Runconf

from .grpc_helpers import (
    context_from_boot_request,
    full_runconf_state,
    node_to_rpc,
    runconf_node_states
)

from .grpc_utils import diff_node_statuses, split_node_path

from .mixins import LockedMixin, QueueMixin
from .rpc_deco import Guard, rpc

_EXPECTED_ERRORS = (RunconfUIException, KeyError, ValueError, OSError)
PathKey = tuple[str, ...]


# ---- FSM ---- #
# Very simple FSM, lets us protect calls that require the backend to be booted/open configuration

class ServiceState(Enum):
    """Where the service is in its lifecycle (derived from the backend, see RunconfService.state)."""

    NOT_BOOTED = auto()
    BOOTED = auto()
    CONFIG_OPEN = auto()


# Why a call is refused, keyed by the state the service is actually in
_REFUSAL = {
    ServiceState.NOT_BOOTED: "Not booted; call boot first",
    ServiceState.BOOTED: "No configuration open; call open_configuration first",
}

def requires(
    *allowed: ServiceState,
    code: grpc.StatusCode = grpc.StatusCode.FAILED_PRECONDITION,
    details: str | None = None,
) -> Guard:
    """@rpc guard: refuse the call unless the service is in one of ``allowed``."""

    def guard(service: "RunconfService") -> None:
        state = service.state
        if state not in allowed:
            raise RunconfGrpcAbort(code=code, details=details or _REFUSAL[state])

    return guard


_NOT_BOOTED = requires(
    ServiceState.NOT_BOOTED,
    code=grpc.StatusCode.ALREADY_EXISTS,
    details="Runconf service is already initialized.",
)
_BOOTED = requires(ServiceState.BOOTED, ServiceState.CONFIG_OPEN)
_OPEN = requires(ServiceState.CONFIG_OPEN)

# RPC #
# TODO Change this name
class RunconfService(runconf_services_pb2_grpc.RunconfServiceServicer, LockedMixin, QueueMixin):
    def __init__(self):
        '''Constructor for the RunconfService class. Initializes the service.'''
        self._runconf: Runconf|None = None  # Placeholder for the RunconfBackend
        LockedMixin.__init__(self)
        QueueMixin.__init__(self)

    @property
    def state(self) -> ServiceState:
        '''Current lifecycle state, read from the backend so it can't drift out of sync.'''
        if self._runconf is None:
            return ServiceState.NOT_BOOTED
        if self._runconf.configuration is None:
            return ServiceState.BOOTED
        return ServiceState.CONFIG_OPEN

    # Main Hooks
    @rpc(guard=_NOT_BOOTED)
    def boot(self, request: bootstrap_pb2.BootRequest) -> configuration_access_pb2.Initialisation:
        '''Boots the Runconf service with the provided request.'''
        ctx = context_from_boot_request(request)
        try:
            self._runconf = Runconf(ctx)
            init = self._initialisation()
        except _EXPECTED_ERRORS as e:
            self._runconf = None
            raise RunconfGrpcAbort(
                code=grpc.StatusCode.INTERNAL,
                details=f"Failed to initialize Runconf service: {e}"
            )

        return init

    @rpc(guard=_BOOTED)
    def initialise(self, request: configuration_access_pb2.RequestInitialisation) -> configuration_access_pb2.Initialisation:
        '''Initializes the Runconf service.'''
        try:
            return self._initialisation()
        except _EXPECTED_ERRORS as e:
            raise RunconfGrpcAbort(
                grpc.StatusCode.INTERNAL, f"Cannot read server state: {e}"
            ) from e


    @rpc(guard=_BOOTED)
    def select_dropdown(self, request: configuration_access_pb2.DropDownSelection) -> configuration_access_pb2.DropDownUpdate:
        '''Handles dropdown selection requests.'''
        
        # Only doing assert here as no actual path can cause this to be None
        assert self._runconf is not None, "Runconf service is not initialized."
        
        key = request.key.lower()
        resets: list[str] = []
        try:
            if key == "version":
                self._runconf.set_daq_version(self._choice(key, request.value))
                # The old session belongs to the old version; every frontend resets it
                self._runconf.set_daq_session(None)
                resets = ["session"]
            elif key == "session":
                self._runconf.set_daq_session(self._choice(key, request.value))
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
            return configuration_access_pb2.DropDownUpdate(response=fail("Failed to list dropdown values", e))
        return configuration_access_pb2.DropDownUpdate(response=response, update=update, resets=resets)



    @rpc(guard=_BOOTED)
    def open_configuration(self, request: configuration_access_pb2.Open) -> configuration_access_pb2.ConfigurationOutcome:
        '''Opens a configuration based on the provided request.'''
        # Only doing assert here as no actual path can cause this to be None
        assert self._runconf is not None, "Runconf service is not initialized."

        try:
            self._runconf.open_selected_session()
            state = self._server_state()
        except _EXPECTED_ERRORS as e:
            return configuration_access_pb2.ConfigurationOutcome(
                response=fail("Failed to open configuration", e)
            )
        self.publish(snapshot=state)
        return configuration_access_pb2.ConfigurationOutcome(response=ok("Opened configuration"), groups=state.groups)

    @rpc(guard=_OPEN)
    def get_node_state(self, request: state_pb2.RequestNodeStatus) -> state_pb2.ResponseNodeStatus:
        '''Retrieves the state of a node based on the provided request.'''
        
        assert self._runconf is not None, "Runconf service is not initialized."
        
        lookup = (
            self._runconf.get_adjustable_values
            if request.node_group == state_pb2.NodeGroup.ADJUSTABLE
            else self._runconf.get_excludable_values
        )
        try:
            group_id, node_id = split_node_path(request.path)
            status = lookup()[group_id][node_id]
        except _EXPECTED_ERRORS as e:
            return state_pb2.ResponseNodeStatus(
                response=fail(f"Node {list(request.path)} not found", e)
            )

        return state_pb2.ResponseNodeStatus(
            response=ok(f"Found {node_id}"),
            nodes=[node_to_rpc(group_id, status, request.node_group)],
        )

    @rpc(guard=_OPEN)
    def set_node_state(self, request: state_pb2.RequestSetNodeValue) -> state_pb2.ResponseNodeStatus:
        '''Sets the state of a node based on the provided request.'''
        assert self._runconf is not None, "Runconf service is not initialized."

        
        kind = request.WhichOneof("node_value")
        try:
            group_id, node_id = split_node_path(request.path)
            if kind is None:
                raise ValueError("node_value not set")
            if kind == "node_status_value":
                if request.node_status_value == state_pb2.NodeStatus.PARENT_EXCLUDED:
                    raise ValueError("PARENT_EXCLUDED is derived and cannot be set")
                value = request.node_status_value == state_pb2.NodeStatus.INCLUDED
            else:
                value = getattr(request, kind)

            before = runconf_node_states(self._runconf)
            if request.node_group == state_pb2.NodeGroup.TOGGLES:
                # Same path the TUI takes: toggle within the excludable collection.
                current = self._runconf.get_excludable_values()[group_id][node_id]
                if bool(value) != bool(current.node.get()):
                    self._runconf.toggle(group_id, node_id)
            else:
                self._runconf.set_value(group_id, node_id, value)
            changed = diff_node_statuses(before, runconf_node_states(self._runconf))
        except _EXPECTED_ERRORS as e:
            return state_pb2.ResponseNodeStatus(
                response=fail(f"Failed to set {list(request.path)}", e)
            )

        reply = state_pb2.ResponseNodeStatus(
            response=ok(f"Set {node_id} to {value}"), nodes=changed
        )
        if changed:
            self.publish(nodes=reply)
        return reply

    @rpc(guard=_BOOTED)
    def get_configuration_info(self, request: configuration_access_pb2.RequestConfigurationInfo) -> configuration_access_pb2.ConfigurationInfo:
        '''Retrieves the current configuration based on the provided request.'''

    @rpc()
    def runconf_command(self, request: main_controls_pb2.RunconfCommandRequest) -> main_controls_pb2.RunconfCommandResponse:
        '''Executes a command (quit, help, create) in the Runconf service based on the provided request.'''

    # Streaming, so not an @rpc: needs its own async generator over a subscriber queue
    def subscribe(self, request: subscription_pb2.RequestSubscribe, context) -> subscription_pb2.StateUpdate:
        '''Handles subscription requests for updates in the Runconf service.'''

    # Internals
    def _initialisation(self) -> configuration_access_pb2.Initialisation:
        # Only doing assert here as no actual path can cause this to be None
        assert self._runconf is not None, "Runconf service is not initialized."
        
        return configuration_access_pb2.Initialisation(
            daq_version=str(self._runconf.get_current_version() or ""),
            apparatus=self._runconf.apparatus,
            # structure holds the initial value for each dropdown
            structure={"version": str(self._runconf.get_default_version() or "")},
            dropdowns=self._dropdowns(),
        )

    def _dropdowns(self) -> dict[str, configuration_access_pb2.DropDownContent]:
        # Only doing assert here as no actual path can cause this to be None
        assert self._runconf is not None, "Runconf service is not initialized."
        
        self._choices = {
            "version": {str(v): v for v in self._runconf.get_daq_versions()},
            "session": {str(s): s for s in self._runconf.get_sessions()},
        }
        return {k: configuration_access_pb2.DropDownContent(values=list(v)) for k, v in self._choices.items()}
    
    def _choice(self, key: str, value: str) -> str | Path | None:
        if not value:
            return None
        try:
            return self._choices[key][value]
        except KeyError:
            raise ValueError(f"{value} is not an available {key} in dropdown {list(self._choices[key].keys())}")

    def _server_state(self) -> subscription_pb2.ServerState:
        """Everything a frontend needs to draw the shared state from scratch."""
        
        # Only doing assert here as no actual path can cause this to be None
        assert self._runconf is not None, "Runconf service is not initialized."

        selection = {}
        for key, value in (
            ("version", self._runconf.get_current_version()),
            ("session", self._runconf.get_current_session()),
        ):
            if value is not None:
                selection[key] = str(value)
        state = subscription_pb2.ServerState(
            initialisation=self._initialisation(),
            selection=selection,
            config_open=self._runconf.configuration is not None,
        )
        if state.config_open:
            state.groups.extend(full_runconf_state(self._runconf))
        return state

