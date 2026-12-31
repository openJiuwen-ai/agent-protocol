"""Authenticated Gateway RPCs. The inbox and the first effective decision belong to Service."""
import asyncio
import json
import math
import time

from ..contracts import WEB_REQUESTS, WebContext
from .approval import redact_bytes
from .reply import describe_fields
from opa_tool_common.collaboration.extended.schema import TEXT, checked_parts, obj, validate

IDENTIFIER = obj("interaction_id", interaction_id=TEXT)
CONVERSATION = obj("conversation_id", conversation_id=TEXT)
ACTION = {"oneOf": [
    obj("interaction_id answer", interaction_id=TEXT, answer=TEXT),
    obj("interaction_id decision", interaction_id=TEXT, decision={"const": "approve"},
        scope={"enum": ["once", "session"]}, note={"type": "string"}),
    obj("interaction_id decision", interaction_id=TEXT, decision={"const": "decline"}, note={"type": "string"}),
]}
STATES = {"pending", "accepted", "consumed", "expired", "withdrawn", "failed", "unknown", "rejected"}


def _contact(address, card):
    return dict(address=address, **({"card": card} if card else {}))


def _confirmation(entry, previews, contact):
    """The snapshot's frozen outbound is authoritative, even if the draft context was lost."""
    out = entry["outbound"]
    target = contact(out["to"], out.get("cardName") or out.get("profile_id"))
    lines = ["收件人 " + out["to"]]
    if target.get("card"):
        lines.append("收件名片 " + target["card"])
    parts = []
    for part in checked_parts(out["parts"]):
        if part["type"] == "file":
            parts.append({k: part[k] for k in ("type", "name", "mime", "size", "sha256")})
            lines.append(f'附件 {part["name"]}（{part["mime"]}，{part["size"]} 字节）\nSHA-256 {part["sha256"]}')
        elif part["type"] == "data":
            text = json.dumps(redact_bytes(part["data"]), ensure_ascii=False, indent=2)
            parts.append(dict(type="data", schema=part["schema"], text=text))
            lines.extend(["结构化数据 " + part["schema"], text])
        else:
            parts.append(dict(type="text", text=part["text"]))
            lines.extend(["拟发送正文", part["text"]])
    if out.get("missing"):
        lines.append(describe_fields(out["missing"]))
    view = dict(title="确认外发", recipient=target, parts=parts, note=entry["content"],
                missing=describe_fields(out.get("missing", [])))
    draft = previews.get(entry.get("call")) if previews else None
    if (draft and draft["task"] == entry.get("task") and draft["request_id"] == entry.get("request_id")):
        view.update(title=draft["title"], note=draft["note"], task=draft["task"], followup=draft["followup"],
                    sender=contact(draft["sender"], draft["sender_card"]), history=draft["history"],
                    complete=draft["complete"], missing=describe_fields(out.get("missing") or draft["missing"]))
    return view, "\n".join(lines)


def public_result(method, result, *, previews=None, contact=_contact):
    if method == "receptions":
        items = []
        for row in result["items"]:
            expires = row["expires"]
            if not math.isfinite(expires) or expires <= time.time():
                continue
            item = {key: row[key] for key in ("conversation_id", "sender", "cardName")}
            if not all(isinstance(v, str) and v for v in item.values()):
                raise ValueError("invalid reception")
            items.append(dict(item, expires_at=expires))
        return dict(items=items)
    if method == "close_local":
        if result.get("closed") is not True:
            raise PermissionError("close not confirmed")
        return {"closed": True}
    if method in ("snapshot", "grants"):
        items = []
        rows = result if isinstance(result, list) else result["items"]
        for entry in rows:
            valid_until = entry.get("expires_at", entry.get("expires"))
            if not math.isfinite(valid_until) or valid_until <= time.time():
                continue
            kind = "permission" if method == "grants" else entry["type"]
            if kind == "native":
                kind = "permission"
            if kind not in ("notice", "ask", "confirm", "permission"):
                raise ValueError("invalid interaction type")
            # Both identities are display-only. Never use an old profile_id as a routable cardName.
            label = "cardName" if "cardName" in entry else "profile_id"
            item = dict(interaction_id=entry["interaction_id"], type=kind, content=entry["content"],
                        expires_at=valid_until)
            item[label] = entry[label]
            if kind == "confirm" and "outbound" in entry:
                item["preview"], plain = _confirmation(entry, previews, contact)
                item["content"] += "\n" + plain
            if not all(isinstance(item[k], str) and item[k] for k in ("interaction_id", "content", label)):
                raise ValueError("invalid item")
            if kind == "permission":
                scopes = entry.get("scopes", ["once"])
                if entry.get("type") == "native":
                    scopes = ["once", "session"] if (entry.get("native") or {}).get("scope_key") else ["once"]
                item["scopes"] = [s for s in ("once", "session") if s in scopes]
            items.append(item)
        return dict(items=items)
    if method == "status":
        state = result["state"]
        if state == "decided":
            # In aec2555 "delivered" can mean that the dispatcher returned the decision.
            # Only host evidence proves that the original interrupt consumed it.
            delivery = result.get("delivery")
            state = delivery if delivery in ("failed", "unknown") else "accepted"
        if state not in STATES:
            raise ValueError("invalid delivery state")
        return {"state": state}
    if result.get("ok") is not True:
        raise PermissionError("decision not accepted")
    return {"ok": True}


class OwnerWeb:
    def __init__(self, runtime):
        self.runtime = runtime
        self.channel = None

    def register(self, channel):
        self.channel = channel
        channel.register_method("opa.session.view", self.view, local_only=True)
        channel.register_method("opa.session.recover", self.account, local_only=True)
        for method in WEB_REQUESTS:
            channel.register_method("opa.owner." + method, self.handler(method), local_only=True)

    def _owner(self, ws):
        uid = getattr(ws, "verified_user_id", None)
        key = getattr(ws, "_jiuwen_ws_id", None)
        if (not uid or not key or not self.runtime.monitor or getattr(ws, "closed", True)
                or getattr(ws, "is_http_outbound", False) or self.channel.ws_by_id(key) is not ws
                or self.runtime.mapping.get(uid) != self.runtime.connection.username):
            raise PermissionError()
        return key

    async def account(self, ws, req_id, params, session_id, user_id=None):
        """Fixed-account Work mode. No username selection or dynamic logout here."""
        try:
            key = self._owner(ws)
            conn = self.runtime.connection
            if params:
                if (set(params) != {"password"} or not isinstance(params["password"], str)
                        or not params["password"] or conn.state != "closed"):
                    raise PermissionError()
                await conn.login(str(key), params["password"])
            self._owner(ws)
            active = conn.active
            if active:
                self._context(ws)
            data = dict(state="online" if active else "login_required" if conn.state == "closed" else "recovering",
                        account=conn.username, agent=f"{conn.username}/{conn.agent}@{conn.org}",
                        userOnline=bool(active), agentOnline=bool(active), webAccountLogin=False,
                        fixedAccount=True, epoch=conn.generation,
                        userRevision=active.principal.user_revision if active else None,
                        expiresAt=conn.session.session_expires_at.timestamp() if active else None)
        except Exception:
            await self.channel.send_response(ws, req_id, ok=False, code="not_permitted", error="OPA login unavailable")
            return
        await self.channel.send_response(ws, req_id, ok=True, payload=data)

    async def view(self, ws, req_id, params, session_id, user_id=None):
        from ...native_gateway.owner_views import month_view, secretary_page
        try:
            context = self._context(ws)
            p = context.connection.principal
            if params.get("view") == "calendar" and set(params) == {"view", "month"}:
                from ...calendars import CalendarIdentity
                identity = CalendarIdentity(p.org, p.username, p.agent, p.user_revision)
                data = await month_view(identity, params["month"])
            elif params.get("view") == "secretary":
                service = self.runtime.service
                if service.address != f"{p.username}/{p.agent}@{p.org}":
                    raise PermissionError()
                data = secretary_page(service.core, service.address, params)
            else:
                raise PermissionError()
            if context != self._context(ws):
                raise PermissionError()
        except Exception:
            await self.channel.send_response(ws, req_id, ok=False, code="not_permitted", error="OPA view unavailable")
            return
        await self.channel.send_response(ws, req_id, ok=True, payload=data)

    def _context(self, ws):
        runtime = self.runtime
        key = self._owner(ws)
        active = runtime.connection.active
        runtime.connection.verify(active)
        if active.principal.username != runtime.connection.username:
            raise PermissionError()
        return WebContext(connection=active, web_connection_id=key)

    def handler(self, method):
        async def invoke(ws, req_id, params, session_id, user_id=None):
            try:
                context = self._context(ws)
                principal = context.connection.principal
                if method in ("snapshot", "grants", "receptions"):
                    if params != {}:
                        raise ValueError()
                else:
                    validate(CONVERSATION if method == "close_local" else
                             ACTION if method == "action" else IDENTIFIER, params)
                request = dict(type=WEB_REQUESTS[method], arguments=dict(params))
                resources = getattr(self.runtime.hook.actions, "resources", None)
                key = params.get("interaction_id", "")
                if resources and key.startswith("local-") and method == "action":
                    response = resources.decide(context.connection, params)
                elif resources and key.startswith("local-") and method == "status":
                    active, state = resources.receipts[key]
                    if active != context.connection:
                        raise PermissionError()
                    response = dict(state=state)
                else:
                    response = await self.runtime.service.dispatch(request, context)
                if self._context(ws) != context:
                    raise PermissionError()
                payload = public_result(method, response, previews=self.runtime.hook.actions.approvals.previews,
                                        contact=getattr(self.runtime.service, "owner_contact", _contact))
                if resources and method == "snapshot":
                    payload["items"].extend(resources.snapshot(context.connection))
                if method == "status":
                    key = params["interaction_id"]
                    if response.get("interaction_id", key) != key:
                        raise PermissionError()
                    local = self.runtime.hook.actions.approvals.status(principal, key)
                    if payload["state"] in ("accepted", "unknown") and local in ("consumed", "failed"):
                        payload["state"] = local
            except Exception as exc:
                code = getattr(exc, "code", None)
                if code not in ("expired", "task_closed", "not_found", "not_permitted"):
                    code = "not_permitted"
                await self.channel.send_response(ws, req_id, ok=False, code=code, error="OPA operation rejected")
                return
            await self.channel.send_response(ws, req_id, ok=True, payload=payload)
            if method in ("action", "revoke", "close_local"):
                await self.notify(principal)
        return invoke

    async def notify(self, principal):
        if not self.channel:
            return
        async def deliver(ws):
            try:
                if self._context(ws).connection.principal == principal:
                    async with asyncio.timeout(2):
                        await self.channel.send_event(ws, "opa.owner.changed", {})
            except Exception:
                # Reconnection always reloads the authoritative snapshot.
                return
        await asyncio.gather(*(deliver(ws) for ws in tuple(self.channel.clients)))
