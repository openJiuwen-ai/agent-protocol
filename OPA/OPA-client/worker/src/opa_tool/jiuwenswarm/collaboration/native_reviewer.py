"""Native assessment for controlled local read-only operations only."""
import json
import time

from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.extended.review import review_fingerprint


def action_view(name, card, payload, policy):
    from jiuwenswarm.agents.harness.common.rails.permissions.auto_reviewer import build_reviewer_action_view
    from jiuwenswarm.agents.harness.common.rails.permissions.root_context import OriginalUserIntentEvidence
    from jiuwenswarm.agents.harness.common.rails.permissions.tool_decision_facts import build_tool_decision_facts

    if name != "secretary_command":
        raise PermissionError("no model review for outbound operations")
    intent = json.dumps(dict(profile=card, **policy), ensure_ascii=False, allow_nan=False)
    evidence = OriginalUserIntentEvidence(source="opa_profile_policy", text=intent)
    facts = build_tool_decision_facts(name, payload, workspace_root=None, original_args_were_valid_object=True)
    return build_reviewer_action_view(
        facts, policy_level="ask", policy_reason="OPA business assessment only. No host permission is granted.",
        allowed_outcomes=("allow_once", "manual", "deny"), no_auto_allow_reason="",
        original_user_intent=evidence, domain_route=None,
    )


class SessionReviewer:
    """Keep only short-lived business opinions for exact native interrupt resumptions."""

    def __init__(self, agent):
        self.agent = agent
        self._pending = {}

    def _current(self):
        from jiuwenswarm.agents.harness.common.rails.permissions.auto_permission_rail import AutoPermissionInterruptRail
        from jiuwenswarm.agents.harness.common.rails.permissions.auto_reviewer import AutoReviewer

        rail = self.agent.find_rail_by_name("AutoPermissionInterruptRail")
        candidates = self.agent.find_rails_by_type((AutoPermissionInterruptRail,))
        reviewer = getattr(rail, "auto_reviewer", None)
        if (len(candidates) != 1 or candidates[0] is not rail or not self.agent.is_registered_rail(rail)
                or not isinstance(reviewer, AutoReviewer)):
            return None
        return reviewer

    async def __call__(self, grant, call, name, args, payload, policy):
        native = self._current()
        if native is None or name != "secretary_command":
            return "confirm"
        # The envelope gets a new request ID on resume. Only the signed
        # original call may consume its previous opinion, never the approval.
        root = grant.get("resumed_from") or grant["rid"]
        key = digest(grant["sid"], grant["turn_id"], grant["task"], grant["card_name"],
                     review_fingerprint(root, grant["identity"], name, args, grant, call))
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[0] > now}
        previous = self._pending.pop(key, None)
        resumed = grant.get("resumed_from") and grant.get("resumed_call") == call
        if resumed and previous and previous[1] is native:
            return previous[2]

        view = action_view(name, grant["card_name"], payload, policy)
        if view.payload_error:
            return "confirm"
        # Record the fail-closed result before the await. Even if the outer
        # deadline cancels the model, native permission resume must not issue
        # another inference or turn the timeout into an automatic approval.
        if not resumed:
            if len(self._pending) >= 32:
                self._pending.pop(next(iter(self._pending)))
            self._pending[key] = (grant["deadline"], native, "confirm")
        result = await native.assess(view)
        if self._current() is not native or time.time() >= grant["deadline"]:
            return "confirm"
        if result.outcome == "deny":
            self._pending.pop(key, None)
            return "deny"
        decision = "allow" if (result.status, result.outcome) == ("approved", "allow_once") else "confirm"
        if not resumed and key in self._pending:
            self._pending[key] = (grant["deadline"], native, decision)
        return decision
