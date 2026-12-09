"""
Reading and changing nodes (toggles and adjustable values) of the open configuration.
"""

import grpc
from runconfschema import state_pb2

from ..grpc_helpers import full_runconf_state, node_to_rpc, runconf_node_states
from ..grpc_utils import diff_node_statuses, split_node_path
from ..rpc_scope import rpc_scope
from ..service_base import _EXPECTED_ERRORS, RunconfServiceBase
from ..status_response import fail, ok


class NodeHandlers(RunconfServiceBase):
    """Get and set node states of the open configuration."""

    async def get_node_state(
        self, request: state_pb2.RequestNodeStatus, context: grpc.aio.ServicerContext
    ) -> state_pb2.ResponseNodeStatus:
        """Retrieves the state of a node based on the provided request."""
        async with rpc_scope(self, context):
            self._check_config_open()
            return await self.run_in_thread(self._get_node_state, request)

    def _get_node_state(
        self, request: state_pb2.RequestNodeStatus
    ) -> state_pb2.ResponseNodeStatus:
        lookup = (
            self.runconf.get_adjustable_values
            if request.node_group == state_pb2.NodeGroup.ADJUSTABLE
            else self.runconf.get_excludable_values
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

    async def set_node_state(
        self, request: state_pb2.RequestSetNodeValue, context: grpc.aio.ServicerContext
    ) -> state_pb2.ResponseNodeStatus:
        """Sets the state of a node based on the provided request."""
        async with rpc_scope(self, context):
            self._check_config_open()
            return await self.run_in_thread(self._set_node_state, request)


    # Okay let's now do a full reset
    async def reset_node_state(
        self, request: state_pb2.RequestReset, context: grpc.aio.ServicerContext
    ) -> state_pb2.ResponseNodeStatus:
        """Resets the entire backend."""
        async with rpc_scope(self, context):
            self._check_config_open()
            return await self.run_in_thread(self._reset_node_state, request)

    async def get_node_groups(
        self, request: state_pb2.RequestNodeGroups, context: grpc.aio.ServicerContext
    ) -> state_pb2.ResponseNodeGroups:
        """Every group with all its nodes: toggle groups first, then adjustable."""
        async with rpc_scope(self, context):
            self._check_config_open()
            return await self.run_in_thread(self._get_node_groups, request)

    def _set_node_state(
        self, request: state_pb2.RequestSetNodeValue
    ) -> state_pb2.ResponseNodeStatus:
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

            before = runconf_node_states(self.runconf)
            if request.node_group == state_pb2.NodeGroup.TOGGLES:
                # Same path the TUI takes: toggle within the excludable collection.
                current = self.runconf.get_excludable_values()[group_id][node_id]
                if bool(value) != bool(current.node.get()):
                    self.runconf.toggle(group_id, node_id)
            else:
                self.runconf.set_value(group_id, node_id, value)
            changed = diff_node_statuses(before, runconf_node_states(self.runconf))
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

    def _reset_node_state(self, request: state_pb2.RequestReset)->state_pb2.ResponseNodeStatus:
        try:
            self._reset()
        except _EXPECTED_ERRORS as e:
            return state_pb2.ResponseNodeStatus(response=fail("Reset failed", e))
        return state_pb2.ResponseNodeStatus(
            response=ok("Reset"), nodes=list(runconf_node_states(self.runconf).values())
        )

    def _get_node_groups(
        self, request: state_pb2.RequestNodeGroups
    ) -> state_pb2.ResponseNodeGroups:
        try:
            groups = full_runconf_state(self.runconf)
        except _EXPECTED_ERRORS as e:
            return state_pb2.ResponseNodeGroups(response=fail("Failed to read node groups", e))
        return state_pb2.ResponseNodeGroups(response=ok("Node groups"), groups=groups)