'''
Runconf gRPC service implementation. Stub can be found in https://github.com/DUNE-DAQ/runconfschema
'''
import asyncio
import functools

import grpc

# Schema imports
from runconfschema import (
    bootstrap_pb2,
    configuration_access_pb2,
    main_controls_pb2,
    runconf_services_pb2_grpc,
    state_pb2,
    subscription_pb2,
)

from runconf_ui.exceptions import RunconfGrpcAbort, RunconfUIException
from runconf_ui.runconf import Runconf

from .grpc_helpers import (
    context_from_boot_request,
)
from .mixins import LockedMixin, QueueMixin

_EXPECTED_ERRORS = (RunconfUIException, KeyError, ValueError, OSError)

# TODO Change this name
class RunconfService(runconf_services_pb2_grpc.RunconfServiceServicer, LockedMixin, QueueMixin):
    def __init__(self):
        '''Constructor for the RunconfService class. Initializes the service.'''
        self._runconf: Runconf|None = None  # Placeholder for the RunconfBackend
        self._lock = asyncio.Lock()  # Lock for thread-safe operations

    # Main Hooks
    def boot(self, request: bootstrap_pb2.BootRequest, context) -> configuration_access_pb2.Initialisation:
        '''Boots the Runconf service with the provided request.'''
        ctx = context_from_boot_request(request)
        if self._runconf is not None:
            raise RunconfGrpcAbort(
                code=grpc.StatusCode.ALREADY_EXISTS,
                details="Runconf service is already initialized."
            )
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
    
    def initialise(self, request: configuration_access_pb2.RequestInitialisation, context) -> configuration_access_pb2.Initialisation:
        '''Initializes the Runconf service.'''
    
    def select_dropdown(self, request: configuration_access_pb2.DropDownSelection, context) -> configuration_access_pb2.DropDownUpdate:
        '''Handles dropdown selection requests.'''
    
    def open_configuration(self, request: configuration_access_pb2.Open, context) -> configuration_access_pb2.ConfigurationOutcome:
        '''Opens a configuration based on the provided request.'''
    
    def get_node_state(self, request: state_pb2.RequestNodeStatus, context) -> state_pb2.ResponseNodeStatus:
        '''Retrieves the state of a node based on the provided request.'''
        
    def set_node_state(self, request: state_pb2.RequestSetNodeValue, context) -> state_pb2.ResponseNodeStatus:
        '''Sets the state of a node based on the provided request.'''
        
    def get_configuration_info(self, request: configuration_access_pb2.RequestConfigurationInfo, context) -> configuration_access_pb2.ConfigurationInfo:
        '''Retrieves the current configuration based on the provided request.'''
        
    def runconf_command(self, request: main_controls_pb2.RunconfCommandRequest, context) -> main_controls_pb2.RunconfCommandResponse:
        '''Executes a command (quit, help, create) in the Runconf service based on the provided request.'''
        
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
