"""
Runconf gRPC service implementation. Stub can be found in https://github.com/DUNE-DAQ/runconfschema

The RPCs live in handlers/, one module per area; shared state and helpers in
service_base.py. RunconfService just combines them.
"""

from runconfschema import runconf_services_pb2_grpc

from .handlers import (
    BootHandlers,
    CommandHandlers,
    ConfigurationHandlers,
    NodeHandlers,
    SubscriptionHandlers,
)


# TODO Change this name
class RunconfService(
    BootHandlers,
    ConfigurationHandlers,
    NodeHandlers,
    CommandHandlers,
    SubscriptionHandlers,
    # Last, so its UNIMPLEMENTED defaults never shadow the handlers above
    runconf_services_pb2_grpc.RunconfServiceServicer,
):
    """One backend, booted once with a context shared by every frontend.

    Boot either with ``start`` (the server's own CLI, through ``serve``) or with a
    single ``boot`` RPC from whoever launches the server. Frontends then
    ``subscribe``: they get a snapshot of the shared state, and from then on every
    change any frontend makes, so they all show the same thing.
    """