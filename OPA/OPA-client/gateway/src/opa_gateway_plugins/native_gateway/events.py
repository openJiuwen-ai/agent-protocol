"""Adapt the OPA read-only projection to native Gateway request/response events."""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import logging
from time import monotonic
from types import SimpleNamespace

from agent_gateway.extensions.registry import ExtensionRegistry
from agent_gateway.extensions_v2.models import (
    EVENT_GATEWAY_DISCONNECT, EVENT_GATEWAY_REQUEST, EVENT_GATEWAY_RESPONSE,
    GatewayRequestOutput, GatewayResponseOutput,
)
from opa_gateway_plugins.native_gateway.web_secretary import targets_secretary

log = logging.getLogger(__name__)


def deny(code="FORBIDDEN", message="秘书会话只读"):
    return GatewayRequestOutput(handled=True, route="deny", error={"code": code, "message": message})


@dataclass
class Reply:
    result: GatewayRequestOutput | None = None
    events: list = field(default_factory=list)

    async def send_response(self, peer, rid, *, ok, payload=None, code=None, error=None):
        self.result = (GatewayRequestOutput(handled=True, route="consume", response=payload)
                       if ok else deny(code, error))

    async def send_event(self, peer, name, payload):
        self.events.append((name, payload))


def current_view():
    try:
        app = ExtensionRegistry.get_instance().get_application_plugin("opa")
    except RuntimeError:
        return None
    return getattr(app, "secretary_view", None) if app and app.is_enabled() else None


async def verified(ops):
    identity = await ops.gateway.identity()
    if identity.get("found") and identity.get("identity_source") == "verified":
        return identity.get("user_id")
    return None


class SecretaryEvents:
    def __init__(self):
        self.pending = OrderedDict()
        self.tasks = set()

    def register(self, registrar):
        registrar.register_event_handler(EVENT_GATEWAY_REQUEST, self.request)
        registrar.register_event_handler(EVENT_GATEWAY_RESPONSE, self.response)
        registrar.register_event_handler(EVENT_GATEWAY_DISCONNECT, self.disconnect)

    def remember(self, req, uid, data):
        # Native list responses carry the request id but no method or filters.
        now = monotonic()
        while self.pending and (len(self.pending) >= 512 or next(iter(self.pending.values()))[0] < now):
            self.pending.popitem(last=False)
        key = req.connection_id, req.request_id
        self.pending.pop(key, None)
        self.pending[key] = now + 30, uid, req.method, data

    async def request(self, event, ops, next_handler):
        req = event.event_input
        if req.entry not in ("ws_frame", "http_dispatch"):
            return await next_handler(event)
        target = targets_secretary(req.params, req.session_id)
        listing = req.entry == "ws_frame" and req.method in ("project.list", "session.list")
        if not target and not listing:
            return await next_handler(event)
        if target and req.method not in ("history.get", "session.get_metadata", "project.get", "project.get_sessions"):
            return deny()
        try:
            result = await next_handler(event)
            if result.route != "forward":
                return result
            view = current_view()
            if not view:
                return deny() if target else result
            if req.entry == "http_dispatch":
                # The upstream HTTP declaration alone is not a verified principal.
                uid = result.user_id if result.identity_source == "verified" else None
                if req.method == "history.get":
                    return deny("UNSUPPORTED", "请通过 WebSocket 查看秘书历史")
            else:
                uid = await verified(ops)
            if not uid or uid not in view.accounts:
                return deny() if target else result
            if not target:
                self.remember(req, uid, dict(req.params))
                return result
            reply = Reply()
            async with asyncio.timeout(3):
                await view.handle(reply, SimpleNamespace(verified_user_id=uid), req.request_id,
                                  req.method, req.params, req.session_id)
            if reply.events:
                self.remember(req, uid, reply.events)
            return reply.result or deny()
        except Exception:
            log.exception("OPA secretary request failed")
            if target:
                return deny("INTERNAL_ERROR", "暂时无法读取秘书记录")
            raise

    async def response(self, event, ops, next_handler):
        frame = event.event_input
        result = await next_handler(event)
        if frame.kind != "response":
            return result
        item = self.pending.pop((frame.connection_id, frame.request_id), None)
        if not item or item[0] < monotonic() or not frame.ok or result.decision != "forward":
            return result
        _, uid, method, data = item
        view = current_view()
        if not view or await verified(ops) != uid:
            return result
        if method == "history.get":
            if frame.payload.get("accepted") and frame.payload.get("session_id") == data[0][1]["session_id"]:
                # Start only from the matching ack hook. Each send passes through the
                # native event queue after the current response handler returns.
                task = asyncio.create_task(self.send_page(ops, frame.connection_id, uid, data))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            return result
        key = "projects" if method == "project.list" else "sessions"
        if not isinstance(frame.payload.get(key), list):
            return result
        payload = dict(frame.payload)
        payload[key] = list(payload[key])
        await view.extend_list(SimpleNamespace(verified_user_id=uid), method, data, payload)
        return GatewayResponseOutput(decision="replace", payload=payload)

    @staticmethod
    async def send_page(ops, connection_id, uid, events):
        try:
            for name, payload in events:
                if await verified(ops) != uid:
                    return
                sent = await ops.gateway.send(connection_id, name, payload)
                if not sent.get("ok"):
                    log.warning("OPA history delivery stopped: %s", sent.get("code"))
                    return
        except Exception:
            log.exception("OPA history delivery failed")

    async def disconnect(self, event, ops, next_handler):
        for key in list(self.pending):
            if key[0] == event.event_input.connection_id:
                self.pending.pop(key, None)
        return await next_handler(event)
