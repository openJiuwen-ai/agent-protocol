"""Translate Client types to the native OPAService dispatch interface.

Personal Web and fixed deployments share the same dispatch code.
"""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from inspect import isawaitable
import json
from uuid import uuid4

from jsonschema import ValidationError
from opa_service import Context, NotDelivered, OutcomeUnknown
from opa_service.core.runtime import ToolDenied
from opa_service.core.ports import permitted
from opa_service.core import protocol
from opa_service.core.assembly import build_service

from .. import contracts as api
from opa_tool_common.collaboration.bindings import digest
from opa_tool_common.collaboration.contract_adapter import text_parts
from ..policy import owner_send_scopes
from opa_tool_common.collaboration.extended import OWNER, RECEPTION
from opa_tool_common.collaboration.extended import schema
from ..contracts import SessionEndContext, VerifiedTaskPage, WebContext, WEB_REQUESTS
from ..extended.web import ACTION, IDENTIFIER, CONVERSATION
from .directory import Directory, is_caller
from .host import CoreHost

PARAMS = {name: name[4:].capitalize() + "ToolParams" for name in OWNER | RECEPTION}


class CoreAdapter:
    """One authenticated owner, Agent and fixed E2A target per Gateway."""

    def __init__(self, *, config, session_runtime, notifier=None, agent, records,
                 login_proof, deployment, builder=build_service, **build_options):
        self.directory = Directory(config, records)
        self.owner_contact = self.directory.owner_contact
        self.agent = agent
        self.address, self.username = self.directory.agents[agent]
        if (deployment["organization"] != config["organization"]
                or set(deployment["agents"]) != {self.address}):
            raise ValueError("Core deployment does not match local identity")
        for limits in (deployment.get("limits"), build_options.get("limits")):
            if limits and {"tokens", "daily_tokens"} & limits.keys():
                raise ValueError("Core token limits require a trusted usage channel")
        self.notifier, self.login_proof = notifier, login_proof
        self.host = CoreHost(self, session_runtime)
        self.core = builder(deployment, host=self.host, **build_options)
        self.lifecycle = asyncio.Lock()
        self.active = self.login = self.principal = self.login_ctx = None
        self.version = self.generation = 0
        self.running = False

    async def start(self):
        await self.core.start()
        self.running = True

    async def stop(self):
        self.running = False
        self.active = self.login = self.principal = self.login_ctx = None
        await self.core.stop()

    def check_active(self, connection=None):
        if (not self.running or not self.active or not self.login
                or self.login.session_expires_at <= datetime.now(timezone.utc)
                or (connection is not None and connection != self.active)):
            raise PermissionError("inactive or stale binding")
        self.host.sessions.verify_connection(self.active)
        return self.active

    async def notify(self):
        if self.notifier and self.active:
            await self.notifier(self.active.principal)

    async def _expire(self):
        if self.login and self.login.session_expires_at <= datetime.now(timezone.utc):
            if self.active:
                await self.core.dispatch({"type": "disconnect"},
                    Context("gateway", self.address, self.active.source.connection_id))
            self.active = self.login = self.principal = self.login_ctx = None
            self.version += 1

    async def _login(self, req, ctx):
        await self._expire()
        if (self.login or not ctx.web_connection_id or not ctx.login_attempt_id
                or req.agents != (self.agent,) or req.username != self.username):
            raise PermissionError("unverified account")
        identity = await self.core.dispatch(dict(type="login",
            credentials=dict(username=req.username, password=req.password)),
            Context("login", connection=ctx.web_connection_id))
        if not isinstance(identity, dict) or identity.get("agent_id") != self.address:
            raise api.ContractError("identity_unresolved")
        # aec2555 does not return an authoritative user revision or binding expiry.
        # Resolve these through the deployment's trusted authentication source only.
        proof = self.login_proof(identity)
        principal, expires = await proof if isawaitable(proof) else proof
        if (not isinstance(principal, api.Principal) or not isinstance(principal.user_revision, str)
                or not principal.user_revision.strip()
                or (principal.agent, principal.username, principal.org) !=
                (self.agent, self.username, self.directory.domain)
                or not isinstance(expires, datetime) or expires.tzinfo is None
                or expires <= datetime.now(timezone.utc)):
            raise api.ContractError("identity_unresolved")
        self.principal, self.login_ctx = principal, ctx
        self.login = api.LoginResult(binding_ref=uuid4().hex, agents=req.agents, session_expires_at=expires)
        self.version += 1
        return self.login

    def _snapshot(self, status):
        state = "active" if self.active else ("pending" if self.login else "closed")
        return api.ConnectionResult(status=status, state=state, state_version=self.version,
                                    active=(self.active,) if self.active else ())

    async def _connection(self, req, ctx):
        await self._expire()
        if not self.login or ctx.binding_ref != self.login.binding_ref:
            raise PermissionError("invalid binding reference")
        event, src = req.event, ctx.source
        if event in ("get_state", "cancel_pending"):
            if src != self.login_ctx:
                raise PermissionError("wrong login attempt")
            if event == "get_state":
                return self._snapshot("snapshot")
            if self.active:
                raise PermissionError("already active")
            self.login = self.login_ctx = self.principal = None
        else:
            if (not isinstance(src, api.E2ASource) or src.agent != self.agent or not src.connection_id
                    or not src.target_ref or src.generation <= 0):
                raise PermissionError("invalid connection")
            if event == "disconnected":
                if not self.active or src != self.active.source:
                    return self._snapshot("stale")
                self.active = None
                await self.core.dispatch({"type": "disconnect"}, Context("gateway", self.address, src.connection_id))
            elif event in ("ready", "replaced"):
                if self.active and src == self.active.source:
                    return self._snapshot("duplicate")
                if src.generation <= self.generation:
                    return self._snapshot("stale")
                self.active = None
                await self.core.dispatch({"type": "ready"}, Context("gateway", self.address, src.connection_id))
                self.generation = src.generation
                self.active = api.ActiveConnection(binding_ref=ctx.binding_ref, source=src, principal=self.principal)
            else:
                raise PermissionError("unsupported event")
        self.version += 1
        return self._snapshot("applied")

    async def dispatch(self, request, context):
        if not self.running:
            raise api.ContractError("unavailable")
        if isinstance(request, api.LoginRequest) and isinstance(context, api.LoginContext):
            async with self.lifecycle:
                return await self._login(request, context)
        if isinstance(request, api.ConnectionEvent) and isinstance(context, api.ConnectionContext):
            async with self.lifecycle:
                return await self._connection(request, context)
        if not isinstance(context, (SessionEndContext, WebContext, api.ToolContext)) or not context.connection:
            raise PermissionError("unsupported source")
        self.check_active(context.connection)
        try:
            if isinstance(context, SessionEndContext):
                if (request != {"type": "session_end"} or not context.session_id
                        or self.host.store.is_secretary(context.session_id)):
                    raise PermissionError("invalid session end")
                return await self.core.dispatch(request, Context("gateway", self.address,
                    context.connection.source.connection_id, context.session_id, "owner"))
            if isinstance(context, WebContext):
                return await self._web(request, context)
            return await self._tool(request, context)
        except OutcomeUnknown:
            if isinstance(request, api.ToolRequest) and request.tool_name == "opa_send":
                return api.ToolResult(payload=dict(status="failed", error=dict(reason="outcome_unknown", retryable=False)))
            raise api.ContractError("submission_unknown") from None
        except NotDelivered:
            if isinstance(request, api.ToolRequest) and request.tool_name == "opa_send":
                return api.ToolResult(payload=dict(status="failed",
                    error=dict(reason="agent_unavailable", retryable=False)))
            raise api.ContractError("agent_unavailable") from None
        except ToolDenied as exc:
            # Only Core's explicit public reason is safe to expose to the model.
            from opa_tool_common.collaboration.contract_adapter import ERRORS
            raise api.ContractError(str(exc) if str(exc) in ERRORS else "not_permitted") from None
        except (KeyError, ValueError, TypeError, ValidationError) as exc:
            reason = "call_conflict" if str(exc) in (
                "call conflict", "call already waiting", "interaction already waiting",
                "reply conflict", "interaction conflict") else "bad_request"
            raise api.ContractError(reason) from None
        finally:
            self.check_active(context.connection)

    async def _web(self, request, context):
        if (not context.web_connection_id or not isinstance(request, dict)
                or set(request) != {"type", "arguments"} or request["type"] not in WEB_REQUESTS.values()):
            raise PermissionError("invalid Web request")
        kind, args = request["type"], request["arguments"]
        if kind in ("snapshot", "grants", "receptions"):
            if args != {}:
                raise PermissionError("invalid query")
        else:
            schema.validate(CONVERSATION if kind == "close_local" else
                            ACTION if kind == "decision" else IDENTIFIER, args)
        if kind == "close_local":
            request = dict(type=kind, conversation_id=args["conversation_id"])
        if kind == "decision":
            # A stale browser tab can still show an approval after its waiting turn exited.
            item = self.core.db.get("pending", args["interaction_id"])
            if not item or item.get("agent") != self.address or await self.host.interrupted_wait(item):
                raise PermissionError("owner interaction has no live wait")
        raw = await self.core.dispatch(request, Context("web", self.address, str(context.web_connection_id), role="owner"))
        if kind == "snapshot":
            for item in raw:
                if item.get("state") != "pending":
                    continue
                lost = await self.host.interrupted_wait(item)
                if lost:
                    # Display a non-actionable notice. Core owns the pending record.
                    item.update(type="notice", content=(
                        "秘书原调用已结束，这项操作未执行。请核对任务进度。" if lost == "failed" else
                        "无法核实秘书原调用的状态，请先核对执行结果，勿重复操作。"))
                    item.pop("outbound", None)
                    item.pop("native", None)
        elif kind == "delivery_status" and raw.get("delivery") == "queued":
            item = self.core.db.get("pending", args["interaction_id"])
            lost = await self.host.interrupted_wait(item)
            if lost:
                raw = dict(raw, delivery=lost)
        return self.directory.owner_projection(kind, raw, self.address)

    def _bind(self, tc):
        if not tc.session_id or not tc.call_id:
            raise PermissionError("missing call identity")
        if (tc.role == "owner" and tc.turn is None and tc.session_id not in self.host.turns
                and not self.host.store.is_secretary(tc.session_id)):
            return Context("e2a", self.address, tc.connection.source.connection_id,
                           tc.session_id, "owner", tc.call_id), None
        turn = self.host.turns.get(tc.session_id)
        if not turn:
            raise PermissionError("no active secretary turn")
        return turn.bind(tc), turn.sender

    async def _interaction(self, request, ctx):
        # Core saves the interaction before waiting. A different coroutine services Web decisions.
        work = asyncio.create_task(self.core.dispatch(request, ctx))
        try:
            await asyncio.sleep(0)
            if not work.done():
                await self.notify()
            return await work
        finally:
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            await self.notify()

    async def _tool(self, req, tc):
        ctx, sender = self._bind(tc)
        if type(req) is dict:
            if (sender is None or req.get("type") != "approval" or set(req) != {"type", "content", "native"}
                    or not isinstance(req["native"], dict)
                    or set(req["native"]) != {"request_id", "interrupt_id", "questions", "scope_key"}
                    or not tc.request_id or not tc.interrupt_id or req["native"]["request_id"] != tc.request_id
                    or req["native"]["interrupt_id"] != tc.interrupt_id or not req["native"]["questions"]):
                raise PermissionError("invalid native approval")
            call = json.dumps(["permission", tc.request_id, tc.interrupt_id])
            return await self._interaction(req, replace(ctx, call=call))
        if not isinstance(req, api.ToolRequest) or req.tool_name not in PARAMS:
            raise PermissionError("unsupported request")
        name = req.tool_name
        if not sender and name not in OWNER:
            raise PermissionError("secretary tool")
        schema.check(name, req.arguments)
        resolver = getattr(self.directory, "resolve_target", None)
        if resolver:
            target = req.arguments if name in ("opa_send", "opa_close") else req.arguments.get("outbound")
            if target and "profile_id" in target and not is_caller(target, sender):
                await resolver(target)
                self.check_active(tc.connection)
        args = self.directory.arguments(name, req.arguments, sender)
        if name == "opa_send":
            if (sender or "task" in args) and "allow_forward" in args:
                raise PermissionError("invalid forwarding flag")
            if not sender and "task" not in args and args.get("allow_forward") is not False:
                # Validate the actual routed operation again. Ordinary send scopes
                # never imply permission to let the peer contact a third party.
                policy = self.host.sessions.hook.policies._read()
                rules = owner_send_scopes(policy, self.agent)
                if args.get("allow_forward") is not True or not self.directory.matching_scopes(rules, req.arguments):
                    raise PermissionError("owner forwarding requires explicit scope")
        if sender:
            forward = name in ("opa_send", "opa_close")
            if name == "opa_notify" and "outbound" in args:
                forward = not is_caller(args["outbound"], sender)
            if forward:
                route = args.get("outbound", args)
                if (not self.host.turns[tc.session_id].forwardable
                        or not permitted(ctx.targets, route["to"], route["profile_id"])):
                    raise PermissionError("target not in trusted context")
        if PARAMS[name] in protocol.SCHEMA["$defs"]:
            protocol.validate(PARAMS[name], args)
        request = dict(type="tool", tool=name, arguments=args)
        if name == "opa_notify":
            raw = await self._interaction(request, ctx)
        else:
            token = None
            if sender and name in ("opa_reply", "opa_send", "opa_close"):
                target = sender["agent"] if name == "opa_reply" else args["to"]
                content = schema.normalized(args.get("content", args.get("parts")))
                token = self.host.authorization.set((ctx, target, digest(content)))
            try:
                raw = await self.core.dispatch(request, ctx)
            finally:
                if token is not None:
                    self.host.authorization.reset(token)
        payload = self.directory.result(name, raw)
        if name != "opa_notify":
            schema.validate(schema.result_schema(name), payload)
        if name == "opa_task" and ctx.role == "owner" and args.get("task") == payload.get("task"):
            return self._task_page(ctx, args, payload)
        return api.ToolResult(payload=payload)

    def _task_page(self, ctx, args, page):
        """Correlate the verified last update with the original owner request.

        Core dispatch has already synchronized and verified this page. Its public
        projection deliberately omits the originating Session and request body.
        Only the co-located adapter can check those against Core's accepted turn.
        """
        readonly = api.ToolResult(payload=page)
        if (page.get("state") != "input_required" or page["conversation_state"] != "open"
                or page["terminal"] or page["more"] or not page["messages"]):
            return readonly
        entries = page["messages"]
        cursor = args.get("cursor", 0)
        if (page["next_cursor"] != cursor + len(entries)
                or any(row["peer_seq"] != n for n, row in enumerate(entries, cursor + 1))):
            return readonly
        msg = entries[-1]["message"]
        if msg["kind"] != "update" or not msg.get("reply_to"):
            return readonly
        task = self.core.db.get("out", [ctx.agent, page["task"]])
        if (not task or task["session"] != ctx.session or task["role"] != "owner" or task["parent"]
                or task["state"] != "input_required" or task["deadline"] <= self.core.clock()
                or task["target"] != page["to"]
                or task["profile_id"] != page["profile_id"]
                or task["accepted_id"] != msg["reply_to"] or not task["requests"]
                or len(task["events"]) != page["next_cursor"]):
            return readonly
        request, update = task["requests"][-1], task["events"][-1]
        if (request["id"] != msg["reply_to"] or any(update[k] != msg[k]
                                                   for k in ("id", "kind", "reply_to", "parts"))):
            return readonly
        try:
            original = text_parts(request["parts"])
            text_parts(msg["parts"])
        except ValueError:
            return readonly
        return VerifiedTaskPage(payload=page, request_text=original, deadline=task["deadline"],
                                missing=tuple(update.get("missing", ())))
