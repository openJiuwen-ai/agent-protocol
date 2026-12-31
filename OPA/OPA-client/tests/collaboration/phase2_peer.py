"""Deterministic Service double. The only business entry point is dispatch."""
import asyncio
import os
from dataclasses import dataclass
import time
from uuid import uuid4

from fixture_service import Peer, Web, c
from opa_gateway_plugins.collaboration.contracts import WebContext
from opa_tool_common.collaboration.extended.schema import normalized


@dataclass
class Item:
    kind: str
    data: dict
    context: c.ToolContext
    future: asyncio.Future
    expires: float
    state: str = "pending"
    used: bool = False

    @property
    def scope(self):
        return (self.data.get("native") or {}).get("scope_key")


class ExtendedPeer(Peer):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.notifier = kwargs["notifier"]
        self.inbox, self.grants = {}, {}
        self.requests, self.sent = [], []

    async def dispatch(self, req, ctx):
        self.requests.append((req, ctx))
        if isinstance(req, (c.LoginRequest, c.ConnectionEvent)):
            return await super().dispatch(req, ctx)
        assert ctx.connection == self.active
        if isinstance(ctx, WebContext):
            assert ctx.web_connection_id and isinstance(req, dict)
            return await self._web(req["type"], req["arguments"])
        assert isinstance(ctx, c.ToolContext)
        if isinstance(req, c.ToolRequest):
            if req.tool_name == "opa_notify":
                assert ctx.turn and ctx.role == "secretary"
                result = await self._notify(req.arguments["type"], req.arguments, ctx)
                return c.ToolResult(payload=result)
            if req.tool_name in ("opa_reply", "opa_send"):
                self._consume(req, ctx)
            self.sent.append(req)
            return await self._tool(req, ctx)
        if req["type"] == "approval":
            assert ctx.turn and req["native"]["request_id"] == ctx.request_id
            assert req["native"]["interrupt_id"] == ctx.interrupt_id
            return await self._notify("permission", req, ctx)
        raise AssertionError("unexpected request")

    def _consume(self, req, ctx):
        # Match the trusted turn, as aec2555 does. The tool never supplies an approval ID.
        for entry in reversed(list(self.inbox.values())):
            if (entry.kind != "confirm" or entry.context.session_id != ctx.session_id
                    or entry.context.turn != ctx.turn or entry.used):
                continue
            args = req.arguments
            outbound = entry.data["outbound"]
            if req.tool_name == "opa_send":
                assert (args["to"], args["profile_id"]) == (outbound["to"], outbound["profile_id"])
            else:
                assert outbound["to"] == "linyue-work/jiuwen@bank.example"
            assert entry.expires > time.time() and entry.future.result()["approved"]
            assert normalized(outbound["parts"]) == normalized(args.get("content", args.get("parts")))
            entry.used = True
            return

    async def _tool(self, req, ctx):
        if os.getenv("OPA_TEST_BATCH") and req.tool_name == "opa_task" and not req.arguments:
            await asyncio.sleep(7)
            return c.ToolResult(payload={"tasks": []})
        if req.tool_name == "opa_close":
            return c.ToolResult(payload={"closed": True})
        return await super().dispatch(req, ctx)

    async def _notify(self, kind, args, ctx):
        key = "cfm_" + uuid4().hex
        entry = Item(kind, args, ctx, asyncio.get_running_loop().create_future(), time.time()+60)
        self.inbox[key] = entry
        if kind == "notice":
            entry.state = "accepted"
        elif entry.scope and self.grants.get(entry.scope, {}).get("expires", 0) > time.time():
            entry.future.set_result(dict(interaction_id=key, approved=True))
            entry.state = "accepted"
        await self.notifier(self.principal)
        if kind == "notice":
            return dict(interaction_id=key, accepted=True)
        try:
            return await entry.future
        except asyncio.CancelledError:
            entry.state = "withdrawn"
            raise

    async def _web(self, method, params):
        if method == "snapshot":
            return [dict(e.data, interaction_id=k, type="native" if e.kind == "permission" else e.kind,
                         cardName=e.context.turn.card_name if e.context.turn else "主人",
                         expires=e.expires, private_locator=e.context.session_id)
                    for k, e in self.inbox.items() if e.state == "pending" or
                    (e.kind == "notice" and e.state == "accepted")]
        if method == "grants":
            return {"items": list(self.grants.values())}
        key = params["interaction_id"]
        entry = self.inbox[key]
        if method == "delivery_status":
            return dict(interaction_id=key, state=entry.state)
        if method == "revoke":
            if self.grants[entry.scope]["interaction_id"] != key:
                raise PermissionError()
            del self.grants[entry.scope]
            return {"ok": True}
        if (method != "decision" or entry.expires <= time.time() or entry.state != "pending"
                or entry.future.done() or (entry.kind == "ask") != ("answer" in params)):
            raise PermissionError()
        scope = params.get("scope", "once")
        approved = params.get("decision") == "approve"
        if scope == "session":
            if not entry.scope or not approved or entry.kind != "permission":
                raise PermissionError()
            self.grants[entry.scope] = dict(interaction_id=key, cardName=entry.context.turn.card_name,
                                            content=entry.data["content"], expires=entry.expires)
        entry.state = "accepted"
        result = dict(answer=params["answer"]) if "answer" in params else dict(
            approved=approved, scope=scope, note=params.get("note",""))
        entry.future.set_result(dict(interaction_id=key, **result))
        return {"ok": True}


class Owner(Web):
    def __init__(self, user):
        super().__init__(user)
        self.clients = [self.peer]
        self.changed = asyncio.Event()
        self.actions = 0

    async def send_event(self, peer, event, value):
        assert peer is self.peer and event == "opa.owner.changed" and value == {}
        self.changed.set()

    async def rpc(self, method, **kwargs):
        await self.methods["opa.owner." + method](self.peer, "web", kwargs, None)
        return self.result

    async def handle_pending(self):
        while True:
            await self.changed.wait()
            self.changed.clear()
            snapshot = await self.rpc("snapshot")
            assert snapshot["ok"], snapshot
            for item in snapshot["payload"]["items"]:
                assert "private_locator" not in item
                if item["type"] != "notice":
                    if os.getenv("OPA_TEST_LONG_WAIT") and item["type"] == "ask":
                        await asyncio.sleep(44)
                    response = dict(answer="同意") if item["type"] == "ask" else dict(decision="approve")
                    accepted = await self.rpc("action", interaction_id=item["interaction_id"], **response)
                    assert accepted["ok"]
                    self.actions += 1
