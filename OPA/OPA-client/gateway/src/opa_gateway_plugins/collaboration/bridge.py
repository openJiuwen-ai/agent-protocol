"""Gateway OPAHook. Consume only verified OPA ClientTool events on the native stream."""
import asyncio
from contextlib import aclosing
from copy import copy
from dataclasses import dataclass, replace
import json
import time
from uuid import uuid4

from e2a.models import E2AEnvelope

from opa_tool_common.collaboration import PLUGIN_ID
from . import contracts as api
from opa_tool_common.collaboration.extended import ALL, schema
from .extended.approval import DisclosureDeclined
from .extended.batch import blocked_calls
from opa_tool_common.collaboration.resource_call import OPTIONS
from ..workspace.actions import WriteApproval
from ..workspace.approval import ApprovalDenied, Issue
from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.contract_adapter import ERRORS
from .continuation import BatchWait


MAX_TOOL_ROUNDS = 16


@dataclass(frozen=True)
class Execution:
    connection: api.ActiveConnection
    sid: str
    identity: str
    deadline: float
    turn: api.TurnRef | None = None
    sender: str = ""
    guide: str = ""
    options: dict | None = None
    approval: WriteApproval | None = None

    @property
    def role(self):
        return "secretary" if self.turn else "owner"


def envelope(method, uid, sid=None, **params):
    return E2AEnvelope(request_id=uuid4().hex, user_id=uid, channel="web", session_id=sid,
                       method=method, params=params, is_stream=method == "chat.send")


@dataclass(frozen=True)
class WaitingPoint:
    name: str
    request_id: str
    interrupt_id: str
    tool_call_id: str | None

    @property
    def call_key(self):
        return self.tool_call_id or self.request_id

    @classmethod
    def read(cls, event):
        if (event.get("source") != "client_tool_interrupt" or
                not all(isinstance(event.get(k), str) and event[k] for k in ("request_id", "interrupt_id"))):
            raise PermissionError("invalid client tool interrupt")
        call = event.get("tool_call_id")
        if call is not None and (not isinstance(call, str) or not call):
            raise PermissionError("invalid tool call id")
        return cls(event["tool_name"], event["request_id"], event["interrupt_id"], call)


@dataclass(frozen=True)
class NativeResume:
    name: str
    call_id: str
    request: str
    root_request_id: str
    arguments: dict
    approved: bool

    def match(self, event):
        if (event.get("tool_name") != self.name or
                (event.get("tool_call_id") or event.get("request_id")) != self.request):
            raise PermissionError("unexpected tool after permission")
        if event["event_type"] == "chat.client_tool_request":
            args = event.get("arguments")
            if isinstance(args, str):
                args = json.loads(args)
            if not self.approved or digest(args) != digest(self.arguments):
                raise PermissionError("mismatched native action")
        elif self.approved and event.get("is_error"):
            return "failed"
        return "consumed"


@dataclass(frozen=True)
class OwnerQuestion:
    signature: str
    connection: api.ActiveConnection
    root: str
    expires: float
    approval_card: str | None

    @classmethod
    def capture(cls, ctx, event, root):
        questions = event.get("questions") or []
        card = None
        if len(questions) == 1 and event.get("kind") == "ask_user":
            q = questions[0]
            options = q.get("options") or []
            if (not q.get("multi_select") and options[:2] == OPTIONS
                    and (len(options) == 2 or len(options) == 3 and options[2].get("label") == "Other")):
                card = q.get("question")
        expires = min(ctx.deadline, time.time() + 120) if card else ctx.deadline
        return cls(digest(ctx.identity, event["request_id"], event["interrupt_id"]),
                   ctx.connection, root, expires, card)


class OPAHook:
    def __init__(self, store, policies, bindings, client):
        self.store, self.policies, self.bindings, self.client = store, policies, bindings, client
        self.active = set()
        self.owner_questions = {}
        self.actions = None
        self.plugin = PLUGIN_ID

    async def answer(self, ctx, rid, point, args, verify, proof=None, *, native_ok=False, blocked=False):
        allowed = ctx.options and point.name in ctx.options["tools"]
        if not allowed:
            raise PermissionError("wrong role")
        verify()
        call_id = digest(ctx.identity, ctx.sid, rid, point.request_id, point.tool_call_id)
        self.store.reserve(call_id, digest(point.name, args), point.interrupt_id)
        tc = api.ToolContext(connection=ctx.connection, session_id=ctx.sid, role=ctx.role, call_id=call_id,
                             envelope_request_id=rid, request_id=point.request_id,
                             interrupt_id=point.interrupt_id, turn=ctx.turn, tool_call_id=point.tool_call_id)
        error = "not_permitted" if blocked else None
        issue = None
        owner_note = ""
        try:
            schema.check(point.name, args)
        except (TypeError, ValueError):
            error = "bad_request"
        except PermissionError:
            error = "not_permitted"
        if not error:
            try:
                payload = await self.actions.execute(ctx, tc, point.name, args, proof, verify, native_ok=native_ok)
            except DisclosureDeclined as exc:
                # Private feedback for this secretary call only. Never echo generic errors.
                error = "owner_declined" if ctx.turn else "not_permitted"
                if ctx.turn:
                    owner_note = exc.note
            except ApprovalDenied as exc:
                error = "not_permitted"
                if ctx.turn and isinstance(exc.issue, Issue):
                    issue = exc.issue
            except (PermissionError, OSError):
                error = "not_permitted"
            except api.ContractError as exc:
                error = exc.code if exc.code in ERRORS else "unavailable"
        verify()
        if error:
            payload = {"error": {"reason": error, "retryable": False}}
            if issue:
                # Local ClientTool feedback only. Never relay exception text or a tool's data.
                payload["error"].update(code=issue.name.lower(), detail=issue.value)
            if owner_note:
                payload["note"] = owner_note
        self.store.mark(call_id, "decided")
        answer = dict(request_id=point.request_id, interrupt_id=point.interrupt_id,
                      result=dict(is_error=bool(error), content=[dict(type="text",
                                  text=json.dumps(payload, ensure_ascii=False))]))
        return call_id, answer

    async def _batch(self, ctx, rid, events, verify, proofs, native_call, *, exhausted=False):
        for field in ("request_id", "interrupt_id", "call_key"):
            if len({getattr(p, field) for p in events}) != len(events):
                raise PermissionError("ambiguous tool batch")
        blocked = set(events) if exhausted else set()
        if not exhausted and len(events) > 1:
            blocked = blocked_calls(ctx, events, self.actions.limits)
        # The Service tracks the latest confirmation per incoming request. A second
        # secretary draft must not replace it between approval and commit.
        disclosure = asyncio.Lock()

        async def execute(point, args):
            async def invoke():
                return await self.answer(ctx, rid, point, args, verify, proofs.get(point),
                                         native_ok=point.call_key == native_call, blocked=point in blocked)

            if ctx.turn and (point.name in ("opa_send", "opa_reply") or
                             (point.name == "opa_notify" and isinstance(args, dict) and args.get("type") == "confirm")):
                async with disclosure:
                    return await invoke()
            return await invoke()

        work = [asyncio.create_task(execute(point, args)) for point, args in events.items()]
        try:
            # Gather preserves the original order even when responses arrive out of order.
            return await asyncio.gather(*work)
        finally:
            for task in work:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*work, return_exceptions=True)

    async def stream(self, ctx, first, verify):
        if not first.request_id or not ctx.sid or first.session_id != ctx.sid or ctx.sid in self.active:
            raise PermissionError("invalid or busy session")
        self.active.add(ctx.sid)
        batch = BatchWait()
        try:
            async with aclosing(self._drive(ctx, first, verify, batch)) as stream:
                async for chunk in stream:
                    # Preserve the original owner request on the Web-facing stream.
                    if chunk.request_id != first.request_id:
                        chunk = copy(chunk)
                        chunk.request_id = first.request_id
                    yield chunk
        finally:
            await batch.close()
            self.active.discard(ctx.sid)
            await self.actions.approvals.settle(ctx.sid, "failed")

    def _host_context(self, ctx, rid, request=None, interrupt=None):
        return api.ToolContext(connection=ctx.connection, session_id=ctx.sid, role=ctx.role,
            call_id=digest(ctx.identity, ctx.sid, rid, request, interrupt), envelope_request_id=rid,
            request_id=request or rid, interrupt_id=interrupt or "", turn=ctx.turn)

    async def _drive(self, ctx, first, verify, batch):
        current = copy(first)
        current.params = dict(first.params or {})
        if "opa_grant" in current.params:
            raise PermissionError("reserved OPA continuation")
        plugins = [] if ctx.turn else [p for p in current.params.get("plugin_names", []) if not p.startswith("opa-")]
        owner_root = None
        approval = None
        if not ctx.turn:
            for sid, saved in list(self.owner_questions.items()):
                if saved.expires <= time.time():
                    del self.owner_questions[sid]
            if current.params.get("source") == "ask_user_interrupt":
                signature = digest(ctx.identity, current.params.get("request_id"), current.params.get("interrupt_id"))
                saved = self.owner_questions.get(ctx.sid)
                if saved and saved.signature == signature and saved.connection == ctx.connection:
                    owner_root = saved.root
                    del self.owner_questions[ctx.sid]
                    approval = WriteApproval.from_answer(saved.approval_card, current.params, saved.expires)
            else:
                self.owner_questions.pop(ctx.sid, None)
        pending = {}
        replied = False
        native_seen = set()
        native_pending = None
        native_rounds = 0
        while True:
            verify()
            if time.time() >= ctx.deadline:
                raise PermissionError("expired")
            current.params["plugin_names"] = [*plugins, self.plugin]
            permission = None
            native_call = None
            proofs = {}
            checks = {}
            records = {}
            tc = self._host_context(ctx, current.request_id)
            meter = self.actions.limits.meter(ctx, tc, waiting=bool(batch.waits))
            events, foreign, end, summary = {}, False, None, None
            # Native answers restore the host's original RootDecisionContext.
            # A client-tool continuation starts its own root after match() consumes the card.
            resumed = native_pending.root_request_id if native_pending else owner_root
            owner_root = None
            targets = self.actions.limits.continuations(ctx)
            # A completed owner batch can use the last slot. Resume the existing
            # answers with no new OPA capabilities, including on a split Worker.
            # Internal checks belong to the batch already in flight.
            exhausted = not batch.waits and batch.calls + native_rounds >= MAX_TOOL_ROUNDS
            limited = exhausted and not ctx.turn
            grant_ctx = replace(ctx, options=dict(ctx.options, tools=[])) if limited else ctx
            with self.bindings.activate(grant_ctx, current.request_id, resume=resumed,
                                        resumed_call=native_pending.request if native_pending else None,
                                        continuations=None if limited else targets,
                                        params=current.params, waits=batch.waits):
                async with meter as observe, aclosing(self.client.send_sourced_stream(current)) as chunks:
                    async for item in chunks:
                        verify()
                        src, chunk = item.source, item.payload
                        if (src.target != self.client.target or src.session_id != ctx.sid or
                                src.request_id != current.request_id or chunk.request_id != current.request_id):
                            raise PermissionError("wrong E2A origin")
                        p = chunk.payload or {}
                        kind = p.get("event_type")
                        if observe:
                            observe(p)
                        if kind == "chat.tool_update" and "opa_native" in p:
                            call = p["tool_call_id"]
                            if not ctx.turn or not self.bindings.remote or call in records:
                                raise PermissionError("unexpected native binding")
                            records[call] = p["opa_native"]
                            continue
                        if native_pending and kind in ("chat.tool_result", "chat.client_tool_request"):
                            state = native_pending.match(p)
                            if kind == "chat.client_tool_request":
                                native_call = native_pending.request
                            await self.actions.approvals.settle(ctx.sid, state, native_pending.call_id)
                            self.store.mark(native_pending.call_id, state)
                            native_pending = None
                        if (not ctx.turn and kind == "chat.ask_user_question"
                                and p.get("source") == "ask_user_interrupt" and p.get("request_id")
                                and p.get("interrupt_id")):
                            # The Work host restores the original root on an ask_user answer.
                            # Only a card from this verified stream may establish that alias.
                            self.owner_questions[ctx.sid] = OwnerQuestion.capture(
                                ctx, p, resumed or current.request_id)
                        if ctx.turn and kind == "chat.ask_user_question":
                            if permission or p.get("source") != "permission_interrupt":
                                raise PermissionError("ambiguous approval")
                            permission = self.bindings.permission(ctx, current.request_id, p,
                                                                  records.get(p.get("request_id")))
                            continue
                        if kind == "chat.tool_result":
                            if batch.waits:
                                raise ConnectionError("unexpected result while waiting")
                            key = (p.get("tool_name"), p.get("tool_call_id"))
                            if key in pending:
                                completed = pending.pop(key)
                                self.store.mark(completed, "consumed")
                                await self.actions.approvals.settle(ctx.sid, "consumed", completed)
                        if kind == "chat.client_tool_request":
                            if p.get("tool_name") in ALL:
                                point = WaitingPoint.read(p)
                                args = p["arguments"]
                                args = json.loads(args) if isinstance(args, str) else args
                                packet = p.get("client_tool") or {}
                                proof = packet.get("opa_review")
                                if point in events and (events[point] != args or proofs[point] != proof
                                                        or checks.get(point) != packet.get("opa_check")):
                                    raise ValueError("call_conflict")
                                if "opa_check" in packet:
                                    if set(packet) != {"opa_check"}:
                                        raise PermissionError("unexpected check fields")
                                    checks[point] = packet["opa_check"]
                                proofs[point] = proof
                                events[point] = args
                                continue
                            foreign = True
                        if kind in ("runtime.error", "chat.error") or (
                            kind == "execution.status" and p.get("state") in {"failed", "rejected", "cancelled"}
                        ):
                            raise RuntimeError("host execution failed")
                        if ctx.turn and (foreign or kind == "chat.ask_user_question"):
                            raise PermissionError("unsupported secretary action")
                        if kind == "execution.status" and p.get("state") == "waiting_client_tools":
                            summary = p.get("pending_client_tools")
                            if events:
                                continue
                        if kind == "chat.final" or chunk.is_complete:
                            end = chunk
                        elif not ctx.turn:
                            yield chunk
            if summary is not None and events and (
                    len(summary) != len(events) or
                    {(e["interrupt_id"], e["request_id"]) for e in summary} !=
                    {(e.interrupt_id, e.request_id) for e in events}):
                raise PermissionError("incomplete tool batch")
            if pending:
                raise ConnectionError("tool consumption unconfirmed")
            if native_pending:
                raise ConnectionError("native approval consumption unconfirmed")
            if batch.waits and (not events or permission):
                raise ConnectionError("missing OPA continuation")
            if permission:
                if batch.calls + native_rounds >= MAX_TOOL_ROUNDS:
                    raise RuntimeError("too many tool calls")
                native_rounds += 1
                if replied or events or foreign or summary:
                    raise PermissionError("mixed approval batch")
                key = (permission["request_id"], permission["interrupt_id"])
                if any(value in native_seen for value in key):
                    raise PermissionError("replayed permission")
                native_seen.update(key)
                tc = self._host_context(ctx, current.request_id, *key)
                self.store.reserve(tc.call_id, digest(permission), tc.interrupt_id)
                self.actions.prepare(ctx, permission["tool_name"], dict(permission["tool_args"]))
                params = await self.actions.approvals.native(ctx, tc, permission, verify)
                verify()
                native_pending = NativeResume(
                    permission["tool_name"], tc.call_id, permission["request_id"],
                    resumed or current.request_id, permission["tool_args"],
                    params["answers"][0]["selected_options"] == ["allow_once"],
                )
                self.store.mark(tc.call_id, "delivery_unknown")
                current = copy(first)
                current.request_id = uuid4().hex
                current.params = dict(params, mode="agent.work.normal", work_mode="work", enable_memory=False)
                continue
            if not events:
                if end is None:
                    raise ConnectionError("missing end of stream")
                if not ctx.turn:
                    yield end
                return
            if foreign:
                raise PermissionError("mixed OPA and foreign client tools")
            if ctx.turn and replied:
                raise PermissionError("only one final reply per turn")
            if exhausted and not limited:
                raise RuntimeError("too many tool calls")
            # Only the first resumed batch can consume the authenticated Web choice.
            dispatch_ctx = replace(ctx, approval=approval) if approval else ctx
            approval = None
            results = await batch.step(ctx, events, checks, lambda: self._batch(
                dispatch_ctx, current.request_id, events, verify, proofs, native_call, exhausted=limited), verify)
            verify()
            answers = []
            for point, (call_id, answer) in zip(events, results, strict=True):
                answers.append(answer)
                if call_id is None:
                    continue
                if point.name == "opa_reply" and not answer["result"]["is_error"]:
                    replied = True
                self.store.mark(call_id, "delivery_unknown")
                pending[(point.name, point.call_key)] = call_id
            current = copy(first)
            current.request_id = uuid4().hex
            current.params = dict(source="client_tool_interrupt", answers=answers)
