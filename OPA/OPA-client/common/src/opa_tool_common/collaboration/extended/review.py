"""Deterministic outbound policy and review fingerprints."""
from ..bindings import digest
from .disclosure import policy_verdict, refusal_draft
from .schema import normalized


def continuation(args, grant):
    target = grant.get("continuations", {}).get(args["task"])
    if (not target or target["to"] != args["to"]
            or args.get("profile_id", target["profile_id"]) != target["profile_id"]):
        raise PermissionError("unbound continuation")
    return target


def review_fingerprint(rid, identity, name, args, grant, tool_call_id):
    if not isinstance(tool_call_id, str) or not tool_call_id:
        raise PermissionError("unbound disclosure review")
    # Seal both the trusted facts and the actual action. Do not reuse decisions
    # across tasks, even when the same secretary and peer repeat the same words.
    scopes = {key: grant.get(key) for key in (
        "send_scopes", "reply_scopes", "reply_context", "sender", "sender_card",
        "trusted_user_turns", "disclosure", "caller")}
    if name == "secretary_command":
        scopes["command_access"] = grant.get("command_access")
    else:
        # Both plugins must agree on the matcher and any replacement draft.
        # The original arguments remain bound even for a fixed refusal.
        scopes["disclosure_version"] = 2
        scopes["refusal_draft"] = refusal_draft(name, args, grant)
    if name == "opa_send" and "task" in args:
        # Bind the target, exact question and its generation, even for identical re-asks.
        return digest(rid, identity, tool_call_id, name, args, scopes, continuation(args, grant))
    return digest(rid, identity, tool_call_id, name, args, scopes)


def outbound(name, args, grant):
    if name == "opa_reply":
        caller = grant["caller"]
        return dict(to=caller["to"], profile_id=caller.get("profile_id"),
                    parts=normalized(args["content"]), **({"missing": args["missing"]} if "missing" in args else {}))
    if name == "opa_send":
        payload = dict(to=args["to"], profile_id=args.get("profile_id"), parts=normalized(args["parts"]))
        if "task" in args:
            payload["task"] = args["task"]
            payload["profile_id"] = continuation(args, grant)["profile_id"]
        if "allow_forward" in args or "sender" not in grant and "task" not in args:
            payload["allow_forward"] = args.get("allow_forward", True)
        return payload
    if name == "opa_notify" and args["type"] == "confirm":
        return dict(to=args["outbound"]["to"], profile_id=args["outbound"].get("profile_id"),
                    parts=normalized(args["outbound"]["parts"]))
    return None


def needs_command_review(name, args):
    return name == "secretary_command" and args.get("command") == "unique_line_count"
