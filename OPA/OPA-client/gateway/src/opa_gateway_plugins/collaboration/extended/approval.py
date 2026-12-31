"""Bind decisions to immutable actions. A receipt does not mean the Worker executed anything."""
import asyncio
from copy import deepcopy
from dataclasses import astuple, replace
import json
import time

from opa_tool_common.collaboration.bindings import digest
from ..dispatch import dispatch_tool
from .reply import describe_fields, owner_context, owner_history
from opa_tool_common.collaboration.extended.schema import checked_parts


class DisclosureDeclined(PermissionError):
    """Only a verified owner's refusal may carry feedback to the waiting secretary."""

    def __init__(self, note: str):
        super().__init__("owner rejected disclosure")
        self.note = note


def redact_bytes(value):
    if isinstance(value, dict):
        return {k: redact_bytes(v) for k, v in value.items() if k != "bytes" or value.get("type") != "file"}
    if isinstance(value, list):
        return [redact_bytes(v) for v in value]
    return value


class Approvals:
    def __init__(self, dispatch, store, notify):
        self.dispatch, self.store, self.notify = dispatch, store, notify
        self.pending = {}
        self.confirmed = {}
        # Only live, Hook-created display facts, keyed by the actual Service call.
        # Neither model text nor a Web client can supply this context.
        self.previews = {}
        with store.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS host_receipts(id TEXT PRIMARY KEY, state TEXT)")

    def status(self, principal, key):
        row = self.store.one("SELECT state FROM host_receipts WHERE id=?", digest(astuple(principal), key))
        return row["state"] if row else None

    async def ask(self, ctx, tc, kind, content, frozen, verify, *, scope=None, implicit=False):
        """Service owns registration and waiting inside a single dispatch."""
        verify()
        deadline = min(ctx.deadline, ctx.options.get("conversation_deadline", ctx.deadline))
        if time.time() >= deadline:
            raise PermissionError("expired")
        original = digest(frozen)
        # An implicit review and the eventual send are distinct operations at one host interrupt.
        # Attribute consumption to the original interrupt, even for a derived review call.
        related = replace(tc, call_id=digest("disclosure", tc.call_id)) if implicit else tc
        args = deepcopy(frozen)
        async with asyncio.timeout(max(0, deadline - time.time())):
            if kind == "permission":
                if not ctx.turn or args.get("source") != "permission_interrupt":
                    raise PermissionError("native permission required")
                event = dict(type="approval", content=content, native=dict(
                    request_id=args["request_id"], interrupt_id=args["interrupt_id"],
                    questions=args["questions"], scope_key=scope))
                sent = digest(event)
                decision = await self.dispatch(event, related)
            else:
                if not ctx.turn:
                    raise PermissionError("not a secretary")
                if implicit:
                    outbound = {k: v for k, v in args["outbound"].items()
                                if k in ("to", "profile_id", "parts") and v is not None}
                    args = dict(type="confirm", content=content, outbound=outbound)
                if kind == "confirm":
                    args["content"] += owner_context(ctx)
                    draft = frozen["args"] if implicit else {}
                    if draft.get("task"):
                        args["content"] += "\n续答任务 " + draft["task"]
                    if draft.get("missing"):
                        args["content"] += "\n" + describe_fields(draft["missing"])
                    # aec2555 compares the approved parts with the normalized signed message.
                    args["outbound"]["parts"] = checked_parts(args["outbound"]["parts"])
                event = args
                sent = digest(event)
                if kind == "confirm":
                    history, complete = owner_history(ctx)
                    self.previews[related.call_id] = dict(
                        task=ctx.turn.task, request_id=ctx.turn.message_id, sender=ctx.sender,
                        sender_card=ctx.options.get("sender_card"), history=history, complete=complete,
                        title=content if implicit else "确认外发", note="" if implicit else content,
                        missing=deepcopy(draft.get("missing", [])), followup=draft.get("task"))
                try:
                    decision = await dispatch_tool(self.dispatch, "opa_notify", args, related)
                finally:
                    if kind == "confirm":
                        self.previews.pop(related.call_id, None)
        if not isinstance(decision, dict):
            raise PermissionError("invalid owner result")
        key = decision.get("interaction_id")
        if not isinstance(key, str) or not key.strip():
            raise PermissionError("missing interaction")
        if kind == "notice":
            verify()
            if decision.get("accepted") is not True:
                raise PermissionError("notice not accepted")
            return dict(interaction_id=key, accepted=True)
        principal = tc.connection.principal
        receipt = digest(astuple(principal), key)
        with self.store.transaction() as db:
            if not db.execute("INSERT OR IGNORE INTO host_receipts VALUES (?, 'accepted')", (receipt,)).rowcount:
                raise PermissionError("replayed owner decision")
        self.pending[receipt] = tc
        try:
            verify()
            if time.time() >= deadline or digest(frozen) != original or digest(event) != sent:
                raise PermissionError("expired or changed approval")
            if kind == "ask":
                if not isinstance(decision.get("answer"), str) or not decision["answer"].strip():
                    raise PermissionError("missing owner answer")
                return dict(interaction_id=key, answer=decision["answer"])
            if type(decision.get("approved")) is not bool:
                raise PermissionError("missing owner decision")
            if decision.get("scope", "once") != "once" and (
                    decision.get("scope") != "session" or not scope or not decision["approved"]):
                raise PermissionError("invalid approval scope")
            note = decision.get("note", "")
            if not isinstance(note, str):
                raise PermissionError("invalid owner note")
            if kind == "confirm":
                # Service matches the latest decision for this request, including
                # a refusal. A changed draft needs a fresh owner decision.
                self.confirmed.pop(ctx.sid, None)
            return dict(interaction_id=key, approved=decision["approved"], note=note)
        except BaseException:
            await self._finish(receipt, "failed")
            raise

    async def _finish(self, receipt, state):
        tc = self.pending.pop(receipt)
        with self.store.transaction() as db:
            db.execute("UPDATE host_receipts SET state=? WHERE id=?", (state, receipt))
        await self.notify(tc.connection.principal)

    async def settle(self, sid, state, call_id=None):
        if call_id is None:
            self.confirmed.pop(sid, None)
        for receipt, tc in list(self.pending.items()):
            if tc.session_id == sid and (call_id is None or tc.call_id == call_id):
                await self._finish(receipt, state)

    async def native(self, ctx, tc, event, verify):
        """Never reconstruct an absent permission request from model or browser fields."""
        questions = event.get("questions")
        request = event.get("request_id")
        if (not ctx.turn or event.get("source") != "permission_interrupt" or not request or
                tc.request_id != request or tc.interrupt_id != event.get("interrupt_id") or
                not isinstance(questions, list) or not questions):
            raise PermissionError("invalid native permission")
        tool = event.get("tool_name")
        if tool not in ctx.options["tools"]:
            raise PermissionError("unavailable tool")
        cards = set()
        details = []
        for question in questions:
            card_id = question.get("card_id", request if len(questions) == 1 else None)
            choices = {o.get("value") for o in question["options"]}
            if (not card_id or card_id in cards or not question.get("question")
                    or not {"allow_once", "reject"} <= choices):
                raise PermissionError("invalid permission card")
            cards.add(card_id)
            details.append({k: question.get(k) for k in ("header", "question", "tool_payload")})
        scope = None
        args = event.get("tool_args")
        if (len(cards) == 1 and tool == "secretary_read" and tool in ctx.options.get("session_tools", ())
                and "session_allow" in choices and isinstance(args, dict) and args
                and args == details[0]["tool_payload"]):
            scope = digest(ctx.identity, ctx.sid, tool, args)
        label = "接待对象 " + ctx.sender + "\n申请操作 " + tool + "\n" + json.dumps(
            [redact_bytes(d["tool_payload"]) for d in details], ensure_ascii=False)
        if scope:
            label += "\n会话授权仅限同一操作与参数，最晚至 " + time.strftime(
                "%Y-%m-%d %H:%M:%S %Z", time.localtime(ctx.options["conversation_deadline"]))
        decision = await self.ask(ctx, tc, "permission", label + owner_context(ctx), event, verify, scope=scope)
        verify()
        result = dict(source="permission_interrupt", request_id=request, query="", answers=[])
        if event.get("interrupt_id"):
            result["interrupt_id"] = event["interrupt_id"]
        for question in questions:
            answer = dict(selected_options=["allow_once" if decision["approved"] else "reject"],
                          custom_input=decision["note"])
            if "card_id" in question:
                answer["card_id"] = question["card_id"]
            result["answers"].append(answer)
        return result
