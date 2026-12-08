"""
Runconf gRPC service implementation. Stub can be found in https://github.com/DUNE-DAQ/runconfschema

The RPCs live in handlers/, one module per area; shared state and helpers in
service_base.py. RunconfService just combines them.
"""

from runconfschema import runconf_services_pb2_grpc, subscription_pb2

from .handlers import BootHandlers, CommandHandlers, ConfigurationHandlers, NodeHandlers


# TODO Change this name
class RunconfService(
    BootHandlers,
    ConfigurationHandlers,
    NodeHandlers,
    CommandHandlers,
    # Last, so its UNIMPLEMENTED defaults never shadow the handlers above
    runconf_services_pb2_grpc.RunconfServiceServicer,
):
    # Streaming, so not a unary rpc_scope call: needs its own async generator over a subscriber queue
    def subscribe(
        self, request: subscription_pb2.RequestSubscribe, context
    ) -> subscription_pb2.StateUpdate:
        """Handles subscription requests for updates in the Runconf service."""
