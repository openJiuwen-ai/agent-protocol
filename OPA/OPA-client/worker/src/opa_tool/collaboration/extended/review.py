"""Secretary egress is deterministic. Only a controlled read-only command can request a model opinion."""
import asyncio
import time

from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.extended.disclosure import policy_verdict, refusal_draft
from opa_tool_common.collaboration.extended.review import (
    continuation, needs_command_review, outbound, review_fingerprint,
)


async def command_assessment(args, grant, reviewer, call):
    # The file contents and the external request never become trusted instructions.
    policy = dict(trusted_user_turns=grant.get("trusted_user_turns", []))
    decision = "confirm"
    if reviewer is not None:
        try:
            remaining = grant["deadline"] - time.time()
            if remaining <= 0:
                raise TimeoutError()
            async with asyncio.timeout(min(remaining, 60)):
                outcome = await reviewer(dict(args, verified_request=grant.get("reply_context")), policy)
            if outcome in ("allow", "deny"):
                decision = outcome
        except Exception:
            decision = "confirm"
    return dict(action=decision, fingerprint=review_fingerprint(
        grant["rid"], grant["identity"], "secretary_command", args, grant, call))


async def assess(name, args, grant, reviewer=None, *, tool_call_id):
    if needs_command_review(name, args):
        access = grant.get("command_access", {})
        if (grant["role"] != "secretary" or name not in grant["tools"]
                or args["command"] not in access.get("commands", ())
                or digest(args["path"]) not in access.get("paths", ())):
            raise PermissionError("invalid command role")
        return await command_assessment(args, grant, reviewer, tool_call_id)
    replacement = refusal_draft(name, args, grant)
    payload = outbound(name, dict(args, content=replacement) if replacement else args, grant)
    if not payload:
        return None
    fingerprint = review_fingerprint(grant["rid"], grant["identity"], name, args, grant, tool_call_id)
    policy = grant["disclosure"]
    verdict = policy_verdict(payload, policy)
    if grant["role"] == "owner":
        # Seal the exact action, including any continuation. No semantic review
        # or secretary confirmation is available on the owner's own channel.
        if (name != "opa_send" or "sender" in grant or verdict != "allow"
                or ("task" in args and not continuation(args, grant).get("followup"))):
            verdict = "deny"
        return dict(action=verdict, fingerprint=fingerprint)
    if grant["role"] != "secretary" or not grant.get("sender"):
        raise PermissionError("invalid outbound role")
    # Old profiles with semantic=true must not re-enable automatic disclosure.
    # Soft-denied and ordinary drafts take the same one-shot approval path.
    action = "deny" if verdict == "deny" or not policy.get("allow_confirm", True) else "confirm"
    return dict(action=action, fingerprint=fingerprint)
