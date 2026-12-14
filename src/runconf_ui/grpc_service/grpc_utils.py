from runconfschema.state_pb2 import NodeStatusInfo


# Small helper
def split_node_path(path) -> tuple[str, str]:
    """[group_id, parent, label] -> ("group_id", "parent__label") as the backend expects."""
    if len(path) < 2:
        raise ValueError(f"Path must be [group, parent__...__node], got {list(path)}")
    return path[0], "__".join(path[1:])


def diff_node_statuses(before, after) -> list[NodeStatusInfo]:
    return [n for k, n in after.items() if before.get(k) != n]
