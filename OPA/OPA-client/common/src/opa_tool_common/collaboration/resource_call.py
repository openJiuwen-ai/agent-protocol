"""Role-scoped local actions. The signed declaration is from Gateway, not the prompt."""
import json
from datetime import datetime
from .bindings import digest

CANCEL = "取消操作"
APPROVE = "确认执行"
OPTIONS = [dict(label=CANCEL, description="不执行本次操作"),
           dict(label=APPROVE, description="仅批准上方列明的本次操作")]


def operation(catalog, args):
    try:
        return catalog["tools"][args["tool_id"]]["operations"][args["operation"]]
    except (KeyError, TypeError) as exc:
        raise PermissionError("unavailable operation") from exc


def normalized(spec, values):
    result = dict(values)
    for key in spec.get("instants", []):
        value = datetime.fromisoformat(values[key])
        if value.utcoffset() is None:
            raise ValueError("timezone required")
        result[key] = value.isoformat()
    for key in spec.get("sets", []):
        if not isinstance(values[key], list) or len(set(values[key])) != len(values[key]):
            raise ValueError("list of distinct values required")
        result[key] = sorted(values[key])
    return result


def receipt(tool, values, task):
    # Correlate a verified peer response. This is not permission to execute.
    return "res-" + digest(tool, values, task)[:24]


def confirmed_targets(tool, values, targets):
    refs = {}
    for task, row in targets.items():
        question = row.get("followup", {}).get("evidence", {}).get("question", "")
        ref = receipt(tool, values, task)
        if ref in question:
            # Workspace tools identify participants by the Agent segment of
            # the verified Core address. Never use the account or display name.
            account, _, address = row["to"].partition("/")
            agent, _, domain = address.partition("@")
            if not account or not agent or not domain or not row.get("profile_id"):
                raise PermissionError("unbound confirmation")
            if agent in refs and refs[agent] != ref:
                raise PermissionError("ambiguous confirmation")
            refs[agent] = ref
    return refs


def offer(catalog, args, targets):
    spec = operation(catalog, args)
    if spec["effect"] != "write":
        raise PermissionError()
    value = normalized(spec, args["args"])
    labels = spec.get("labels", {})
    rows = [spec["prompt"], "执行账号 " + catalog["account"]]
    for key, field in sorted(value.items()):
        rows.append(f"{labels.get(key, key)}  {json.dumps(field, ensure_ascii=False)}")
    refs = confirmed_targets(args["tool_id"], value, targets)
    if refs:
        rows.append("已确认  " + "、".join(sorted(refs)))
    rows.append("核对码 " + digest(catalog["version"], args, refs)[:16])
    return "\n".join(rows)
