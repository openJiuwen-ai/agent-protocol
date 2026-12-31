"""Checks shared by Agent declarations, Gateway execution and Service callbacks."""
from copy import deepcopy
from dataclasses import asdict
import hmac
import json
import time

from opa_tool_common.collaboration.extended import LOCAL, OWNER, RECEPTION
from ...workspace.actions import Resources
from .approval import Approvals, DisclosureDeclined
from ..contracts import VerifiedTaskPage
from ..dispatch import dispatch_result
from opa_tool_common.collaboration.extended.disclosure import refusal_draft
from .limits import Limits
from .resources import Workspace, command_paths, path_rule, validate_resources
from opa_tool_common.collaboration.extended.review import needs_command_review, outbound, policy_verdict, review_fingerprint
from opa_tool_common.collaboration.extended.schema import result
from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.contract_adapter import text_parts
from .reply import ReplyEvidence
from ..policy import disclosure, forwarding, owner_send_scopes, reply_policy


def scope_for(policy, message=None, *, root=None, deadline=None, owner_agent=None, permitted_targets=None,
              directory=None, caller=None):
    opts = dict(disclosure=disclosure(policy), tools=sorted(OWNER))
    if message is None:
        scopes = owner_send_scopes(policy, owner_agent)
        # An absent restriction and a configured list for other agents differ.
        if policy.get("send"):
            opts["send_scopes"] = scopes
        return opts
    opts.update(reply_policy(policy, message["from"]["agent"], message["from"].get("cardName")))
    tools = set(RECEPTION)
    resources = policy.get("resources", {}) if message["origin"] == "owner" else {}
    validate_resources(resources)
    for key in ("commands", "session_tools", "preapproved"):
        values = resources.get(key, [])
        if not isinstance(values, list) or not all(isinstance(s, str) and s for s in values):
            raise ValueError("invalid resource policy")
    for key in ("max_bytes", "max_changed_lines"):
        if key in resources and (type(resources[key]) is not int or resources[key] < 0):
            raise ValueError("invalid resource limit")
    for key, limit in policy.get("budget", {}).items():
        if (key not in ("task_ms", "daily_ms", "task_tokens", "daily_tokens")
                or type(limit) is not int or limit < 0):
            raise ValueError("invalid budget")
    if resources.get("read"):
        tools.add("secretary_read")
        if resources.get("commands"):
            tools.add("secretary_command")
            opts["command_access"] = dict(commands=resources["commands"], paths=command_paths(resources))
    if any(resources.get(action) for action in ("write", "move", "delete")):
        tools.add("secretary_write")
    if resources.get("shares"):
        tools.add("secretary_external")
    count, targets, scopes = forwarding(policy)
    # Only the Service can constrain this turn. Missing targets in the early
    # contract, or a "targets" field embedded in a message, grant no forwarding.
    if permitted_targets is None:
        permitted_targets = ()
    if not isinstance(permitted_targets, (tuple, list, set, frozenset)) or not all(
            (isinstance(t, str) and t) or
            (isinstance(t, tuple) and len(t) == 2 and all(isinstance(k, str) and k for k in t))
            for t in permitted_targets):
        raise PermissionError("invalid Service forwarding context")
    # Never broaden a profile-specific Service grant to all profiles of the Agent.
    selected = []
    allowed = set()
    if directory:
        for rule in targets:
            key = rule["to"], rule["cardName"]
            target = directory.policy_target(*key)
            if target and (target["to"] in permitted_targets or
                           (target["to"], target["profile_id"]) in permitted_targets):
                selected.append(target)
                allowed.add(key)
    targets = selected
    scopes = [s for s in scopes if (s["to"], s["card"]) in allowed]
    if (message["origin"] == "owner" and message.get("label", {}).get("forward") == "domain"
            and targets and count > 0):
        tools.update(OWNER)
        if scopes:
            opts["send_scopes"] = scopes
    else:
        targets = []
    if not caller:
        if message["origin"] == "secretary":
            raise PermissionError("missing caller profile")
        caller = {"to": message["from"]["agent"]}
    opts.update(tools=sorted(tools), caller=caller, sender=message["from"]["agent"],
                sender_card=message["from"].get("cardName"), forward_targets=targets,
                max_children=count, root=str(root), resources=resources,
                session_tools=sorted(set(resources.get("session_tools", [])) & {"secretary_read"}),
                conversation_deadline=deadline, budget=policy.get("budget", {}))
    return opts


class Actions:
    def __init__(self, dispatch, hook, notify):
        self.dispatch, self.hook = dispatch, hook
        self.limits = Limits(hook.store, hook.policies)
        self.resources = Resources(notify, self.limits)
        self.replies = ReplyEvidence()
        self.workspace = Workspace(hook.store)
        self.approvals = Approvals(dispatch, hook.store, notify)

    def prepare(self, ctx, name, args):
        if name not in ctx.options["tools"]:
            raise PermissionError("not granted")
        if ctx.turn:
            evidence = ctx.options.get("reply_context")
            if (not evidence or evidence.get("turn") != asdict(ctx.turn)
                    or ctx.sender != ctx.options.get("sender")):
                raise PermissionError("unbound task evidence")
        task = args.get("task")
        row = self.limits.targets(ctx, args)
        if ctx.turn and name == "opa_task" and task and not row:
            raise PermissionError("task not created by this parent")
        if name == "opa_send" and task:
            if not ctx.turn and not self.limits.continuations(ctx, task).get(task, {}).get("followup"):
                raise PermissionError("missing verified follow-up")
            if (not row or row["state"] != "input_required" or row["agent"] != args["to"]
                    or row["card"] != args.get("profile_id", row["card"]) or "allow_forward" in args):
                raise PermissionError("invalid continuation")
            args["profile_id"] = row["card"]
        if not ctx.turn:
            if name == "opa_send" and not task:
                args.setdefault("allow_forward", True)
            return
        self.limits.remaining(ctx)
        if name == "opa_reply":
            self.resources.validate_reply(ctx, json.dumps(args["content"], ensure_ascii=False))
        if name in LOCAL:
            path_rule(ctx, name, args)
        if name in ("opa_send", "opa_close"):
            target = {"to": args["to"], "profile_id": args["profile_id"]}
            if "allow_forward" in args or target not in ctx.options["forward_targets"]:
                raise PermissionError("forward target or origin denied")
            if name == "opa_send" and not task and self.hook.store.one(
                    "SELECT count(*) FROM forward_slots WHERE scope=?", self.limits.scope(ctx))[0] >= ctx.options["max_children"]:
                raise PermissionError("fan-out exhausted")
            if name == "opa_close" and not self.hook.store.one(
                    "SELECT 1 FROM sent WHERE scope=? AND agent=? AND card=?",
                    self.limits.scope(ctx), args["to"], args["profile_id"]):
                raise PermissionError("cannot close unrelated conversation")

    def verify_review(self, ctx, tc, name, original, proof, grant):
        if not isinstance(proof, dict):
            raise PermissionError("no disclosure review")
        expected = review_fingerprint(tc.envelope_request_id, ctx.identity, name, original, grant,
                                      tc.tool_call_id or tc.request_id)
        action = proof.get("action")
        tag = self.hook.bindings.review_tag(ctx.sid, expected, action)
        if (proof.get("fingerprint") != expected or not isinstance(proof.get("tag"), str)
                or not hmac.compare_digest(tag.encode(), proof["tag"].encode())):
            raise PermissionError("changed review")
        if action not in ("allow", "confirm"):
            raise PermissionError("outbound denied")
        return action

    async def execute(self, ctx, tc, name, original, proof, verify, *, native_ok=False):
        args = deepcopy(original)
        self.prepare(ctx, name, args)
        if name in ("workspace_read", "workspace_tool"):
            return await self.resources.execute(ctx, name, args, verify, tc.tool_call_id or tc.request_id)
        if name in LOCAL:
            # No profile, session grant or model can preapprove a mutation or shared access.
            required = name in ("secretary_write", "secretary_external")
            if needs_command_review(name, args):
                required = self.verify_review(ctx, tc, name, original, proof, ctx.options) != "allow"
            if required and not native_ok:
                # Only a matched native permission_interrupt can create a tool-approval card.
                raise PermissionError("native permission required")
            return await self.workspace.run(ctx, name, args, verify)
        if name == "opa_notify" and args["type"] != "confirm":
            retry = self.resources.retry_question(ctx, args["content"]) if args["type"] == "ask" else None
            answer = await self.approvals.ask(ctx, tc, args["type"], args["content"], args, verify)
            if args["type"] == "ask":
                self.replies.owner_answer(ctx, args["content"], answer["answer"])
                if retry:
                    retry.answer(answer["answer"])
            return answer
        following = name == "opa_send" and "task" in args
        grant = ctx.options
        if following:
            grant = dict(grant, continuations=self.limits.continuations(ctx, args["task"]))
        replacement = refusal_draft(name, original, grant)
        if replacement:
            args["content"] = replacement
        proposed = outbound(name, args, grant)
        if proposed:
            review = self.verify_review(ctx, tc, name, original, proof, grant)
            local = policy_verdict(proposed, ctx.options["disclosure"])
            if (local == "deny" or (ctx.turn and review != "confirm")
                    or (not ctx.turn and local != "allow")):
                raise PermissionError("denied by current policy")
            if name == "opa_notify":
                if not ctx.options["disclosure"].get("allow_confirm", True):
                    raise PermissionError("confirmation is not permitted")
                caller = ctx.options["caller"]
                target = dict(to=proposed["to"], profile_id=proposed["profile_id"])
                if target == dict(to=caller["to"], profile_id=caller.get("profile_id")):
                    intended = "opa_reply"
                elif "opa_send" in ctx.options["tools"] and target in ctx.options["forward_targets"]:
                    intended = "opa_send"
                else:
                    raise PermissionError("invalid confirmation target")
                token = digest(ctx.identity, ctx.sid, asdict(ctx.turn), intended, proposed)
                answer = await self.approvals.ask(ctx, tc, "confirm", args["content"], args, verify)
                if answer["approved"]:
                    self.approvals.confirmed.setdefault(ctx.sid, {})[token] = answer["interaction_id"]
                return answer
            if not ctx.turn and name == "opa_send" and not following:
                await self.hook.policies.resolve_owner_target(ctx.options.get("send_scopes", ()), args)
                verify()
            self.hook.policies.authorize(ctx, name, args, review=review)
            if ctx.turn:
                # A separate opa_notify(confirm) covers one identical draft only.
                # It carries no follow-up task, question or missing-field semantics.
                token = digest(ctx.identity, ctx.sid, asdict(ctx.turn), name, proposed)
                saved = self.approvals.confirmed.get(ctx.sid, {}).pop(token, None)
                if replacement or not saved or args.get("task") or args.get("type", "final") != "final":
                    operation = ("转问" if name == "opa_send" else
                                 "补问" if args.get("type") == "ask" else "正式回复")
                    answer = await self.approvals.ask(ctx, tc, "confirm",
                        "确认外发 · " + operation
                        + ("（原稿已拦截，请确认是否改发以下固定拒答）" if replacement else ""),
                        dict(outbound=proposed, args=args), verify, implicit=True)
                    if not answer["approved"]:
                        raise DisclosureDeclined(answer["note"])
                # Re-read the current policy even when consuming an explicit confirmation.
                self.hook.policies.authorize(ctx, name, args, review=review)
                if name == "opa_reply":
                    # A local decision may have expired while the outbound card was open.
                    self.resources.validate_reply(ctx, json.dumps(args["content"], ensure_ascii=False))
        verify()
        if time.time() >= ctx.deadline:
            raise PermissionError("expired")
        if ctx.turn:
            self.limits.remaining(ctx)
        if ctx.turn and name == "opa_send" and not args.get("task"):
            self.limits.reserve_child(ctx, tc.call_id)
        if following:
            # Approval may have suspended this call. Re-read before consuming the question.
            if self.limits.continuations(ctx, args["task"]) != grant["continuations"]:
                raise PermissionError("follow-up changed while awaiting approval")
            self.limits.claim(ctx, args)
        # Service matches and consumes approvals under the trusted turn when it commits the message.
        # A model argument cannot supply an approval ID, a task owner or an execution claim.
        response = await dispatch_result(self.dispatch, name, deepcopy(args), tc)
        verify()
        payload = result(name, args, response.payload)
        if name == "opa_reply":
            self.replies.committed(ctx, args)
        if name in ("opa_send", "opa_task"):
            request = None
            if name == "opa_send" and payload.get("status") == "needs_input":
                try:
                    request = list(text_parts(args["parts"]))
                except ValueError:
                    pass  # Never copy attachments or data parts into review evidence.
            page = response if name == "opa_task" and isinstance(response, VerifiedTaskPage) else None
            self.limits.remember(ctx, payload, request=request, page=page)
        if ctx.turn and name == "opa_find":
            payload["cards"] = [card for card in payload["cards"] if
                dict(to=card["agent_id"], profile_id=card["profile_id"]) in ctx.options["forward_targets"]]
        if ctx.turn and name == "opa_task" and "tasks" in payload:
            payload["tasks"] = [item for item in payload["tasks"]
                                if (row := self.limits.targets(ctx, item)) and row["agent"] == item["to"]
                                and row["card"] == item["profile_id"]]
        if name == "opa_close":
            self.limits.close(ctx, args)
        return payload
