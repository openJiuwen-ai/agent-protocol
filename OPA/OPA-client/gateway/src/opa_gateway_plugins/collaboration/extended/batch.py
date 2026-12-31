"""Admission of a single native ClientTool batch, before any of its effects run."""
from itertools import combinations

from opa_tool_common.collaboration.resource_call import operation

from opa_tool_common.collaboration.extended import LOCAL, schema


def _relation(name, args, row):
    if name == "opa_notify":
        args = args.get("outbound", {})
    if row is not None:
        return row["agent"], row["card"]
    if "to" in args:
        return args["to"], args.get("profile_id")
    return None


def _conflict(left, right):
    a, x, first = left
    b, y, second = right
    names = {a, b}
    # Both ask and final commit a transition of this turn. A sibling cannot
    # provide input to that decision until the next inference.
    if "workspace_tool" in names:
        return True
    if "opa_reply" in names:
        return True
    if "opa_find" in names:
        return False
    if names & LOCAL:
        if not names <= LOCAL or x.get("share") != y.get("share"):
            return False
        if not names.intersection({"secretary_write", "secretary_external"}):
            return False
        first_paths = {x["path"], x.get("destination", x["path"])}
        second_paths = {y["path"], y.get("destination", y["path"])}
        return bool(first_paths & second_paths)
    if a == b == "opa_task":
        return False
    if x.get("task") and x["task"] == y.get("task"):
        return True
    if "opa_task" in names:
        # An unscoped list cannot take a consistent snapshot during mutations.
        if names & {"opa_send", "opa_close"}:
            query, target = (x, first) if a == "opa_task" else (y, second)
            return not query.get("task") or ("opa_close" in names and
                                             (target is None or first == second))
        return False
    if "opa_notify" in names and (x.get("type") == "ask" or y.get("type") == "ask"):
        return True
    # At most one send, close or confirmation per reception relationship.
    return first is not None and first == second


def blocked_calls(ctx, events, limits):
    """Return per-call rejections. Never choose an order for contradictory writes."""
    admitted, blocked = {}, set()
    for point, args in events.items():
        if point.name not in ctx.options["tools"]:
            raise PermissionError("wrong role")
        try:
            schema.check(point.name, args)
        except (TypeError, ValueError):
            continue  # answer() returns bad_request without dispatching.
        row = limits.targets(ctx, args)
        name = point.name
        if name == "workspace_tool" and operation(ctx.options["catalog"], args)["effect"] == "read":
            name = "workspace_read"
        admitted[point] = (name, args, _relation(name, args, row))
    for left, right in combinations(admitted, 2):
        if _conflict(admitted[left], admitted[right]):
            blocked.update((left, right))
    return blocked
