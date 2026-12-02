'''
Runconf gRPC service implementation. Stub can be found in https://github.com/DUNE-DAQ/runconfschema
'''
# Schema imports
from runconfschema import (
    bootstrap_pb2,
    configuration_access_pb2,
    main_controls_pb2,
    runconf_services_pb2_grpc,
    state_pb2,
    subscription_pb2,
)

from runconf_ui.backend import RunconfUIBackend

# TODO Change this name

class RunconfService(runconf_services_pb2_grpc.RunconfServiceServicer):
    def __init__(self):
        '''Constructor for the RunconfService class. Initializes the service.'''
        self._runconf: RunconfUIBackend|None = None  # Placeholder for the RunconfBackend
    
    def boot(self, request: bootstrap_pb2.BootRequest, context) -> configuration_access_pb2.Initialisation:
        '''Boots the Runconf service with the provided request.'''
    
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