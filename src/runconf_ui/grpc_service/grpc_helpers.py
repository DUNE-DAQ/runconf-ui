"""Helpers for converting between gRPC and internal representations."""

from pathlib import Path
from typing import Any

from runconfschema.bootstrap_pb2 import BootRequest
from runconfschema.configuration_access_pb2 import ConfigTreeNode
from runconfschema.state_pb2 import GroupNodes, NodeGroup, NodeStatusInfo
from runconfschema.main_controls_pb2 import RunconfCommandResponse
from runconfschema.common_pb2 import Response
from runconfschema.state_pb2 import NodeStatus as NodeStatusRpc

from runconf_ui import Runconf, RunconfContext
from runconf_ui.repo_manager import RepoManagerType
from runconf_ui.state_tree import NodeStatus, State
from runconf_ui.utils.rendering import DrawItem

PathKey = tuple[str, ...]

_STATE_TO_RPC = {
    State.INCLUDED: NodeStatusRpc.INCLUDED,
    State.EXCLUDED: NodeStatusRpc.EXCLUDED,
    State.PARENT_EXCLUDED: NodeStatusRpc.PARENT_EXCLUDED,
}


def set_typed_value(info: NodeStatusInfo, value: Any) -> None:
    """Fill the NodeStatusInfo.value oneof from a python value (None -> unset). (little bit hacky)"""
    if value is None:
        return
    if isinstance(value, bool):  # before int: bool is an int subclass
        info.bool_value = value
    elif isinstance(value, int):
        info.int_value = value
    elif isinstance(value, float):
        info.double_value = value
    else:
        info.string_value = str(value)


def node_to_rpc(group_id: str, status: NodeStatus, node_group: int) -> NodeStatusInfo:
    """Backend NodeStatus -> NodeStatusInfo. Path is [group_id, *status.path parts]."""
    info = NodeStatusInfo(
        node_state=_STATE_TO_RPC[status.state],
        node_path=[group_id, *(status.path or "").split("__")],
        tooltip=status.node.tooltip,
        node_group=node_group,
        label=status.node.label,
    )
    set_typed_value(info, status.node.get())
    return info


def system_tree_to_rpc(
    item: DrawItem, group_id: str, node_group: int, index: dict
) -> NodeStatusInfo:
    """System hierarchy (DrawItems built from NodeStatus) -> nested NodeStatusInfo.
    Only nodes present in the group's index get a node_path."""
    status: NodeStatus = item.source
    info = NodeStatusInfo(
        node_state=_STATE_TO_RPC[item.state],
        label=item.label,
        tooltip=status.node.tooltip,
        node_group=node_group,
        children=[
            system_tree_to_rpc(c, group_id, node_group, index) for c in item.children
        ],
    )
    if status.path in index:
        info.node_path.extend([group_id, *status.path.split("__")])
    set_typed_value(info, status.node.get())
    return info


def config_items_to_rpc(items: list[DrawItem]) -> list[ConfigTreeNode]:
    out = []
    for item in items:
        node = ConfigTreeNode(
            label=item.label, children=config_items_to_rpc(item.children)
        )
        if item.state is not None:
            node.state = _STATE_TO_RPC[item.state]
        out.append(node)
    return out


def context_from_boot_request(request: BootRequest) -> RunconfContext:
    """BootRequest -> RunconfContext (unset optional fields become None)."""

    def opt(field: str) -> str | None:
        return getattr(request, field) if request.HasField(field) else None

    return RunconfContext(
        apparatus=request.apparatus,
        conf_directory=Path(request.conf_directory),
        repo_type=RepoManagerType.from_string(request.manager_type),
        config_file_name=opt("config_file_name"),
        base_url=opt("base_url"),
        ops_url=opt("ops_url"),
        output_directory=Path(request.output_directory or "shifter-configs"),
    )


def full_runconf_state(runconf: Runconf):
    """Full node state: toggle groups, then adjustable groups."""
    excludable, adjustable = runconf.get_groups()
    kinds = (
        (NodeGroup.TOGGLES, excludable, runconf.get_excludable_values()),
        (NodeGroup.ADJUSTABLE, adjustable, runconf.get_adjustable_values()),
    )
    out = []
    for node_group, groups, flat in kinds:
        for group in groups:
            index = flat.get(group.id, {})
            msg = GroupNodes(
                group_id=group.id,
                node_group=node_group,
                nodes=[node_to_rpc(group.id, s, node_group) for s in index.values()],
                systems=[
                    system_tree_to_rpc(
                        runconf.get_system_tree(system),
                        group.id,
                        node_group,
                        index,
                    )
                    for system in group.systems
                ],
            )
            if group.view_panel:
                msg.view_panel = group.view_panel
            out.append(msg)
    return out


def runconf_node_states(runconf: Runconf) -> dict[PathKey, NodeStatusInfo]:
    """Flat view of every toggle/adjustable node, keyed by full path."""

    out: dict[PathKey, NodeStatusInfo] = {}
    groups = (
        (NodeGroup.TOGGLES, runconf.get_excludable_values()),
        (NodeGroup.ADJUSTABLE, runconf.get_adjustable_values()),
    )
    for node_group, by_group in groups:
        for group_id, nodes in by_group.items():
            for status in nodes.values():
                info = node_to_rpc(group_id, status, node_group)
                out[(str(node_group), *info.node_path)] = info
    return out


def runconf_command_response(cmd, response: Response, details=None) -> RunconfCommandResponse:
    out = RunconfCommandResponse(command=cmd, response=response)
    if details is not None:
        out.details.Pack(details)
    return out
