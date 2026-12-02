'''Helpers for converting between gRPC and internal representations.'''

from pathlib import Path
from typing import Any

from runconfschema.bootstrap_pb2 import BootRequest
from runconfschema.configuration_access_pb2 import ConfigTreeNode
from runconfschema.state_pb2 import NodeStatus as NodeStatusRpc
from runconfschema.state_pb2 import NodeStatusInfo

from runconf_ui.backend import RunconfContext
from runconf_ui.repo_manager import RepoManagerType
from runconf_ui.state_tree import NodeStatus, State
from runconf_ui.utils.rendering import DrawItem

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


def boot_request_from_context(ctx: RunconfContext) -> BootRequest:
    """RunconfContext -> BootRequest, for launchers that boot a server remotely."""
    request = BootRequest(
        apparatus=ctx.apparatus,
        manager_type=ctx.repo_type.value,
        conf_directory=str(ctx.conf_directory),
        output_directory=str(ctx.output_directory),
    )
    for field in ("config_file_name", "base_url", "ops_url"):
        value = getattr(ctx, field)
        if value:
            setattr(request, field, value)
    return request
