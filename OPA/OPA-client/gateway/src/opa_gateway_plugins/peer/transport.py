"""Translate OPA requests to Peer SDK operations without creating a second socket."""
import asyncio

from opa_service.core.ports import ConversationClosed, NotDelivered
from opa_service.core.protocol import uid
from opa_service.core.rpc import OpaRpc


class OpaPeerTransport(OpaRpc):
    relay_url = None
    direct = True

    def __init__(self, center, port, sdk):
        self.center, self.port, self.sdk = center, port, sdk
        self.connected = port.connected

    @property
    def ready(self):
        return self.center.route is not None

    async def start(self, receive, page):
        self.receive, self.page = receive, page
        self.port.on_message(self.incoming)
        await self.port.start()

    async def stop(self):
        await self.port.close()

    async def incoming(self, item):
        local, sender = item.local.subject, item.sender.subject
        payload = item.message.body
        cards = self._cards(payload, local, incoming=True)
        await self._authorize(local, sender, cards, item.sender.route, outbound=False, payload=payload)
        rpc = self.center.codec.payload(payload, (sender, local))
        await self._serve(item.reply_ref, item.sender.route, rpc, local, sender, cards)

    async def _authorize(self, local, remote, cards, route, *, outbound, payload=None):
        account, name = self.center.identity(remote)
        row = await self._parties(local, name, cards, outbound=outbound)
        if row["username"] != account or row["route"] != route:
            raise PermissionError("Agent or route changed")
        if payload is not None:
            active = {k["kid"] for k in row["keys"]}
            params = payload.get("params", {})
            for body in (params.get("message"), params.get("auth"), payload.get("result")):
                if body and "sig" in body and body["sig"]["kid"] not in active:
                    raise PermissionError("Inactive signing key")

    async def _write(self, reply_ref, source, rpc, local, sender, cards):
        await self._authorize(local, sender, cards, source, outbound=True)
        message = self.sdk.PeerMessage("response", rpc["id"], rpc)
        try:
            await self.port.reply(reply_ref, message)
        except self.sdk.NotPublished as exc:
            raise NotDelivered("Reply link unavailable") from exc

    async def _call(self, card, method, params, sender, recipient):
        if card.get("agent_id", recipient) != recipient:
            raise PermissionError("Authorized target changed")
        payload = self.center.codec.payload(dict(jsonrpc="2.0", method=method, params=params))
        cards = self._cards(payload, sender, incoming=False)
        route = card["gateway_id"]
        await self._authorize(sender, recipient, cards, route, outbound=True)
        deadline = asyncio.get_running_loop().time() + self.port.timeout
        try:
            actor = self.port.actor(sender)
            if method == "opa.event":
                event = self.sdk.PeerMessage("event", None, payload)
                return await self.port.send(actor, recipient, event, deadline=deadline)
            payload["id"] = uid("rpc")
            request = self.sdk.PeerMessage("request", payload["id"], payload)
            reply = await self.port.call(actor, recipient, request, deadline=deadline)
        except self.sdk.NotPublished as exc:
            raise NotDelivered("Direct peer unavailable") from exc
        await self._authorize(sender, recipient, cards, route, outbound=False, payload=reply)
        reply = self.center.codec.payload(reply, (recipient, sender))
        if "result" in reply:
            return reply["result"]
        error = reply["error"]
        if error.get("code") == -32004 and error.get("message") == "not_delivered":
            raise NotDelivered("Destination unavailable")
        if error.get("data") == dict(reason="conversation_closed", retryable=False):
            raise ConversationClosed("conversation_closed")
        raise ConnectionError("Uncertain remote outcome")
