"""
boot and initialise RPCs.
"""

import grpc
from runconfschema import bootstrap_pb2, configuration_access_pb2

from runconf_ui.exceptions import RunconfGrpcAbort
from runconf_ui.runconf import Runconf

from ..grpc_helpers import context_from_boot_request
from ..rpc_scope import rpc_scope
from ..service_base import _EXPECTED_ERRORS, RunconfServiceBase


class BootHandlers(RunconfServiceBase):
    """Create the backend, and hand frontends its initial state."""

    async def boot(
        self, request: bootstrap_pb2.BootRequest, context: grpc.aio.ServicerContext
    ) -> configuration_access_pb2.Initialisation:
        """Boots the Runconf service with the provided request."""
        async with rpc_scope(self, context):
            if self._runconf is not None:
                raise RunconfGrpcAbort(
                    grpc.StatusCode.ALREADY_EXISTS,
                    "Runconf service is already initialized.",
                )
            return await self.run_in_thread(self._boot, request)

    def _boot(
        self, request: bootstrap_pb2.BootRequest
    ) -> configuration_access_pb2.Initialisation:
        ctx = context_from_boot_request(request)
        try:
            self._runconf = Runconf(ctx)
            init = self._initialisation()
        except _EXPECTED_ERRORS as e:
            self._runconf = None
            raise RunconfGrpcAbort(
                code=grpc.StatusCode.INTERNAL,
                details=f"Failed to initialize Runconf service: {e}",
            )

        return init

    async def initialise(
        self,
        request: configuration_access_pb2.RequestInitialisation,
        context: grpc.aio.ServicerContext,
    ) -> configuration_access_pb2.Initialisation:
        """Initializes the Runconf service."""
        async with rpc_scope(self, context):
            self._check_booted()
            return await self.run_in_thread(self._initialise, request)

    def _initialise(
        self, request: configuration_access_pb2.RequestInitialisation
    ) -> configuration_access_pb2.Initialisation:
        try:
            return self._initialisation()
        except _EXPECTED_ERRORS as e:
            raise RunconfGrpcAbort(
                grpc.StatusCode.INTERNAL, f"Cannot read server state: {e}"
            ) from e
