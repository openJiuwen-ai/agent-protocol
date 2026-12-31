"""Constrained local operations. Workspace scripts propose results, never authorize effects."""
import asyncio
from dataclasses import dataclass
import json
import re
import sqlite3
import subprocess
import time
from uuid import uuid4

from jsonschema import Draft202012Validator
from opa_tool_common.collaboration.resource_call import (
    APPROVE, confirmed_targets, normalized, offer, operation, receipt,
)
from ..calendars import workspace_tool_enabled
from . import binding, catalog, database, digest, pinned, require, state, state_key, summary
from .approval import REOPEN, ApprovalDenied, Issue, Reapplication, approval_timeout, require_approval
from .runner import run


@dataclass(frozen=True)
class WriteApproval:
    call: str
    question: str
    expires: float

    @classmethod
    def from_answer(cls, card, params, expires):
        answers = params.get("answers")
        if not card or not isinstance(answers, list) or len(answers) != 1:
            return None
        a = answers[0]
        if (not isinstance(a, dict) or a.get("question") != card or a.get("selected_options") != [APPROVE]
                or a.get("custom_input") or a.get("disposition")):
            return None
        return cls(params["request_id"], card, expires)


def current(principal, plan, db=None):
    require(binding(principal, db) == plan)
    pinned(plan, "workspace.yaml")


def source(plan, tool):
    require(workspace_tool_enabled(plan["tools"][tool]))
    pinned(plan, f"tools/{tool}/tool.yaml")
    return pinned(plan, plan["tools"][tool]["entry"])


def validate(spec, params):
    require(isinstance(params, dict) and len(json.dumps(params, allow_nan=False)) < 8192)
    require(Draft202012Validator(spec["params"]).is_valid(params))
    return normalized(spec, params)


def decision(db, token):
    row = db.execute("SELECT expires,body FROM decisions WHERE id=?", (token,)).fetchone()
    if not row:
        return None
    expires, body = row
    data = json.loads(body)
    require(isinstance(expires, (int, float)) and isinstance(data, dict)
            and type(data.get("approved")) is bool and isinstance(data.get("value"), dict)
            and isinstance(data.get("for"), str))
    return expires, data


def public_view(principal, plan, name, params):
    """Only views explicitly declared by the published tool can run here."""
    current(principal, plan)
    view = catalog(plan, principal.agent, "view")
    candidates = [(tool, spec) for tool, doc in view["tools"].items()
                  for spec in doc["operations"].values() if spec.get("view") == name]
    if not candidates:
        return None
    require(len(candidates) == 1)
    tool, spec = candidates[0]
    with database() as db:
        _, data = state(db, state_key(principal, plan, tool))
    output = run(source(plan, tool), dict(owner=principal.agent, op=name, args=validate(spec, params), state=data))
    current(principal, plan)
    require(set(output) == {"result"})
    return output["result"]


class Resources:
    def __init__(self, notify, limits):
        self.notify, self.limits = notify, limits
        self.receipts, self.pending, self.retries = {}, {}, {}

    def snapshot(self, connection):
        return [dict(item) for active, item, future in self.pending.values()
                if connection == active and item["expires_at"] > time.time() and not future.done()]

    def decide(self, connection, params):
        active, item, future = self.pending[params["interaction_id"]]
        require(active == connection and item["expires_at"] > time.time() and not future.done()
                and params.get("decision") in ("approve", "decline") and params.get("scope", "once") == "once")
        approved = params["decision"] == "approve"
        self.receipts[params["interaction_id"]] = (connection, "accepted" if approved else "rejected")
        if len(self.receipts) > 256:
            self.receipts.pop(next(iter(self.receipts)))
        future.set_result(approved)
        return {"ok": True}

    async def confirm(self, ctx, spec, value, verify):
        require(ctx.turn)
        key = "local-" + uuid4().hex
        seconds = approval_timeout(ctx.options["resources"])
        now = time.time()
        require(now < ctx.deadline)
        expires = min(now + seconds, ctx.deadline)
        fields = [spec["prompt"], "申请方 " + ctx.sender]
        for k, v in sorted(value.items()):
            fields.append(spec.get("labels", {}).get(k, k) + "  " + json.dumps(v, ensure_ascii=False))
        item = dict(interaction_id=key, type="resource", content="\n".join(fields), expires_at=expires,
                    cardName=ctx.turn.card_name)
        future = asyncio.get_running_loop().create_future()
        verify()
        self.pending[key] = (ctx.connection, item, future)
        try:
            await self.notify(ctx.connection.principal)
            try:
                answer = await asyncio.wait_for(future, max(0, expires - time.time()))
            except TimeoutError:
                # Only expiration of the actual card wait can enable a retry.
                return None, key
            # decide() checked when the click arrived. The task deadline and
            # live permissions are checked separately before storing a decision.
            return answer, key
        finally:
            self.pending.pop(key, None)
            await self.notify(ctx.connection.principal)

    @staticmethod
    def task(ctx):
        return digest(ctx.sid, ctx.identity, ctx.sender, ctx.turn.card_name, ctx.turn.task)

    def retry_question(self, ctx, content):
        if not ctx.turn or REOPEN not in content:
            return None
        item = self.retries.get(self.task(ctx))
        if item:
            item.reserve_question(ctx.turn.turn_id, content, time.time())
        return item

    def validate_reply(self, ctx, text):
        refs = re.findall(r"res-[a-f0-9]{24}", text)
        if not refs:
            return
        tool = ctx.options.get("local_decision_tool")
        if not ctx.turn or not tool:
            raise ApprovalDenied(Issue.MISSING_AUTHORIZATION)
        try:
            with database() as db:
                plan = binding(ctx.connection.principal, db)
                if (not plan or plan["version"] != ctx.options["catalog"]["version"]
                        or not workspace_tool_enabled(plan["tools"][tool])):
                    raise ApprovalDenied(Issue.MISSING_AUTHORIZATION)
                token = digest(plan["version"], self.task(ctx), tool)
                stored = require_approval(decision(db, token), time.time())
        except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise PermissionError("local decision unavailable") from exc
        expected = receipt(tool, stored["value"], ctx.turn.task)
        if any(ref != expected for ref in refs):
            raise ApprovalDenied(Issue.RECEIPT_MISMATCH)

    async def execute(self, ctx, name, args, verify, call):
        try:
            return await self._execute(ctx, name, args, verify, call)
        except ApprovalDenied:
            raise
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ImportError,
                OverflowError, sqlite3.Error, subprocess.SubprocessError) as exc:
            raise PermissionError("local resource unavailable") from exc

    async def _execute(self, ctx, name, args, verify, call):
        verify()
        user = ctx.connection.principal
        plan = binding(user)
        require(plan and ctx.deadline > time.time())
        current(user, plan)
        if ctx.turn:
            require(ctx.turn.origin == "owner" and ctx.turn.card_name == plan["card"]
                    and ctx.sender in plan["visitors"] and ctx.options.get("sender_card") is None)
        view = catalog(plan, user.agent, ctx.role)
        require(ctx.options["catalog"] == view)
        if name == "workspace_read":
            key = args["resource_id"]
            if key == "catalog":
                return summary(view)
            require(key in view["resources"])
            doc = plan["resources"][key]
            body = pinned(plan, doc["file"])
            verify()
            current(user, plan)
            require(len(body.encode()) <= 16384)
            return dict(id=key, body=body)
        spec = operation(view, args)
        value = validate(spec, args["args"])
        tool, op, effect = args["tool_id"], args["operation"], spec["effect"]
        code = source(plan, tool)
        data_key = state_key(user, plan, tool)
        token = digest(plan["version"], self.task(ctx), tool) if ctx.turn else ""
        targets = self.limits.continuations(ctx) if not ctx.turn else {}
        refs = confirmed_targets(tool, value, targets)
        with database() as db:
            revision, data = state(db, data_key)
            prior = decision(db, token)
        stored = prior[1] if prior else None
        if effect == "write":
            require(not ctx.turn and ctx.approval and ctx.approval.call == call
                    and ctx.approval.expires > time.time() and ctx.approval.question == offer(view, args, targets))
        if effect in ("grant", "redeem"):
            require(ctx.turn and ctx.options["reply_context"]["complete"])
        if effect == "redeem":
            stored = require_approval(prior, time.time())
            require(stored["for"] == op)
            request = "\n".join(ctx.options["reply_context"]["history"][-1]["request"])
            require(all(isinstance(v, str) and re.search(r"(?<![A-Za-z0-9_.-])"+re.escape(v)+r"(?![A-Za-z0-9_-])", request)
                        for v in value.values()))
        if effect == "grant":
            proposal = digest(token, op, value)
            now = time.time()
            for k, entry in list(self.retries.items()):
                if entry.until <= now:
                    del self.retries[k]
            retry = self.retries.get(self.task(ctx))
            if retry and not prior:
                # Spend the one recheck even if the tool reports a conflict or fails.
                retry.consume(ctx.turn.turn_id, proposal, now)
        original = stored["value"] if effect == "redeem" else value
        source_ref = digest(tool, original)[:32]
        payload = dict(op=op, args=value, owner=user.agent, state=data, sender=ctx.sender.split("/")[0],
                       confirmed=refs, source=source_ref, original=original)
        output = await asyncio.to_thread(run, code, payload)
        verify()
        current(user, plan)
        require(source(plan, tool) == code)
        result = output["result"]
        require(isinstance(result, dict) and len(json.dumps(result)) < 16384)
        if effect == "grant":
            require("next" not in output)
            if not output.get("eligible"):
                return result
            if prior:
                if prior[0] <= time.time():
                    raise ApprovalDenied(Issue.AUTHORIZATION_EXPIRED)
                require(stored["value"] == value and stored["for"] == spec["redeem"])
                approved = stored["approved"]
            else:
                approved, decision_id = await self.confirm(ctx, spec, value, verify)
                if approved is None:
                    verify()
                    may_request = not retry and time.time() < ctx.deadline
                    if may_request:
                        self.retries[self.task(ctx)] = Reapplication(
                            ctx.turn.turn_id, ctx.deadline, value[spec["key"]], proposal)
                    return dict(approved=False, status="timed_out", may_request_once=may_request)
                self.receipts[decision_id] = (ctx.connection, "failed")
                verify()
                with database(True) as db:
                    current(user, plan, db)
                    require(source(plan, tool) == code and state(db, data_key)[0] == revision)
                    require(time.time() < ctx.deadline)
                    row = dict(approved=approved, value=value, **{"for":spec["redeem"]})
                    db.execute("INSERT INTO decisions VALUES (?,?,?)",
                               (token, min(ctx.deadline, time.time()+3600), json.dumps(row)))
                self.receipts[decision_id] = (ctx.connection, "consumed" if approved else "rejected")
            ctx.options["local_decision_tool"] = tool
            if not approved:
                self.retries[self.task(ctx)] = Reapplication(
                    ctx.turn.turn_id, ctx.deadline, value[spec["key"]], proposal, status="spent")
            reply = dict(approved=approved)
            if approved:
                reply["consent"] = receipt(tool, value, ctx.turn.task)
            return reply
        if "next" not in output:
            return result
        require(effect in ("write", "redeem") and isinstance(output["next"], dict))
        record = json.dumps(output["next"], allow_nan=False)
        require(len(record) <= 512000)
        with database(True) as db:
            verify()
            current(user, plan, db)
            require(source(plan, tool) == code and state(db, data_key)[0] == revision)
            require(ctx.deadline > time.time())
            if effect == "write":
                require(ctx.approval.expires > time.time() and ctx.approval.question ==
                        offer(view, args, self.limits.continuations(ctx)))
            else:
                require(prior[0] > time.time())
            if output["next"] != data:
                revision += 1
                db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?)", (data_key, revision, record))
        with database() as db:
            require(state(db, data_key) == (revision, output["next"]))
        verify()
        result["verified"] = True
        if effect == "write":
            result["source_ref"] = source_ref
        return result
