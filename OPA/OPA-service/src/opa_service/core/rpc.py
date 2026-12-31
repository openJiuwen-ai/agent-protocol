"""OPA application RPC and profile authorization shared by Relay and direct connections."""
import asyncio

from .ports import ConversationClosed, NotDelivered
from .protocol import validate


class OpaRpc:
    task_cards = None

    def _cards(self, rpc, local, *, incoming):
        """Return local and remote Profile names, or None for an Agent party."""
        method = rpc.get("method")
        if not method:
            return self.pending[rpc["id"]][2]
        params = rpc["params"]
        if method == "opa.ping":
            return None, None
        if method == "opa.send":
            msg = params["message"]
            pair = msg["from"].get("cardName"), msg["cardName"]
            if msg["kind"] == "close" and self.task_cards:
                pair = self.task_cards(local, msg, incoming, close=True) or pair
        elif method in ("opa.event", "opa.task.sync") and self.task_cards:
            event = method == "opa.event"
            pair = self.task_cards(local, params["message"] if event else params, incoming != event)
            if event:
                pair = pair[::-1]
        else:
            raise PermissionError("unknown task parties")
        return pair[::-1] if incoming else pair

    async def _parties(self, local, remote, cards, *, outbound):
        binding = self.center.sessions[local]
        connection = binding.connection
        _, row = await asyncio.gather(
            self.center.live_row(local, binding.agent, cards[0], own=True,
                                 public=outbound and cards[0] is None),
            self.center.live_row(local, remote, cards[1]))
        if self.center.sessions.get(local) is not binding or not self.center.is_active(local, connection):
            raise PermissionError("local connection changed")
        return row

    async def _serve(self, socket, source, rpc, local, sender, cards):
        method, rpc_id = rpc["method"], rpc.get("id")
        try:
            params = rpc["params"]
            if method == "opa.event":
                if "id" in rpc:
                    return
                validate("MessageEvent", params)
                if params["peer_seq"] != params["message"]["seq"]:
                    return
                await self.receive(params["message"], source_gateway=source)
                return
            if type(rpc_id) not in (str, int):
                return
            if method == "opa.send" and params["message"]["kind"] in ("request", "close"):
                result = await self.receive(params["message"], source_gateway=source)
            elif method == "opa.task.sync":
                result = await self.page(params, source_gateway=source, expected_recipient=local)
            elif method == "opa.ping" and params["node"] == source:
                result = dict(node=self.center.route, versions=["2.0"], capabilities=["task_sync"])
            else:
                raise ValueError("invalid RPC")
            reply = dict(result=result)
        except ConversationClosed:
            reply = dict(error=dict(code=-32010, message="conversation_closed",
                                    data=dict(reason="conversation_closed", retryable=False)))
        except NotDelivered:
            reply = dict(error=dict(code=-32004, message="not_delivered"))
        except Exception:
            if rpc_id is None:
                return
            reply = dict(error=dict(code=-32602, message="request rejected"))
        try:
            payload = self.center.codec.payload(dict(jsonrpc="2.0", id=rpc_id, **reply))
            await self._write(socket, source, payload, local, sender, cards)
        except (NotDelivered, ConnectionError, TimeoutError):
            pass  # caller reconciles an uncertain outcome

    async def send(self, card, message):
        parties = message["from"]["agent"], message["to"]
        if message["kind"] in ("request", "close"):
            return await self._call(card, "opa.send", dict(message=message), *parties)
        params = dict(type="message", peer_seq=message["seq"], message=message)
        return await self._call(card, "opa.event", params, *parties)

    async def sync(self, card, query):
        return await self._call(card, "opa.task.sync", query, query["auth"]["agent"], card["agent_id"])

    async def ping(self, card, sender):
        result = await self._call(card, "opa.ping", dict(node=self.center.route), sender, card["agent_id"])
        if result.get("node") != card["gateway_id"] or "2.0" not in result.get("versions", []):
            raise ValueError("incompatible peer")
        return result
