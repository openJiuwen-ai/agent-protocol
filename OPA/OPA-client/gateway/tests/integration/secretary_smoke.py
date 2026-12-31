"""Exercise secretary interrupts with the production OPA modules and a scripted AgentServer."""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from opa_gateway_plugins.native_gateway.delivery import AgentDelivery
from opa_service.confirmation import Confirmations
from opa_service.messaging import OPAMessaging
from opa_service.transport import transport_config
from opa_service.service import OPAService
from opa_service.state_store import OPAStateStore


class ScriptedAgent:
    def __init__(self):
        self.open = set()
        self.started = set()
        self.closed = []
        self.continued = []

    @staticmethod
    def chunk(payload, complete=False):
        return SimpleNamespace(payload=payload, is_complete=complete)

    async def send_request_stream(self, request):
        session, params = request.session_id, request.params
        assert request.method == "chat.send" and session in self.open
        yield self.chunk({"event_type": "execution.status", "request_id": request.request_id, "state": "accepted"})
        if session not in self.started:
            assert "Review" in params["query"]
            self.started.add(session)
            tool, args = "opa_notify", {"purpose": "action", "summary": "Review budget",
                                        "action": {"tool": "review", "params": {"quarter": 4}}}
        elif params.get("source") == "client_tool_interrupt":
            answer, = params["answers"]
            result = answer["result"]
            assert not result["is_error"], result
            value = json.loads(result["content"][0]["text"])
            if answer["interrupt_id"] == "opa_ask":
                assert value == {"sent": True}
                yield self.chunk({"event_type": "chat.final", "content": "Suppress this final"}, True)
                return
            assert value["decision"] == "approve" and value["signed_confirmation"]["sig"]["value"]
            tool, args = "opa_ask", {"question": "Which version?",
                                    "missing": [{"path": "/version", "required": True, "schema": {"type": "string"}}]}
        else:
            assert request.method == "chat.send" and session in self.open and "v2" in params["query"]
            self.continued.append(session)
            yield self.chunk({"event_type": "chat.final", "content": "Reviewed v2"}, True)
            return
        ids = {"interrupt_id": tool, "request_id": tool + "-call"}
        yield self.chunk({**ids, "event_type": "chat.client_tool_request", "source": "client_tool_interrupt",
                          "tool_name": tool, "arguments": args})
        yield self.chunk({"event_type": "execution.status", "state": "waiting_client_tools",
                          "request_id": request.request_id, "pending_client_tools": [ids]}, True)

    async def send_request(self, request, *, timeout=None):
        if request.method == "session.create":
            session = "opa-" + request.params["create_token"]
            assert session not in self.open
            self.open.add(session)
            return SimpleNamespace(ok=True, payload={"session_id": session})
        assert request.method == "session.delete"
        assert request.session_id == request.params["session_id"]
        self.open.remove(request.session_id)
        self.closed.append(request.session_id)
        return SimpleNamespace(ok=True, payload={"closed": True})


class Directory:
    async def find_account(self, user):
        return {"identifier": f"urn:test:{user}", "data": {
            "name": user, "supportedInterfaces": [{"url": f"https://{user}.example/a2a"}],
        }}


async def run(workspace):
    workspace.mkdir(parents=True)
    secret = Fernet(Fernet.generate_key())
    store = OPAStateStore(workspace / "opa.sqlite3",
                          encrypt=lambda value: secret.encrypt(json.dumps(value).encode()).decode(),
                          decrypt=lambda value: json.loads(secret.decrypt(value.encode())),
                          audit_key=b"local-smoke-audit-key")
    cards, updates = asyncio.Queue(), asyncio.Queue()

    async def publish(user, event, payload):
        assert user == "bob"
        if event == "opa.confirm.card":
            cards.put_nowait(payload["request"])

    async def enqueue(message):
        assert message.session_id == "owner" and "input_mode" not in message.params
        updates.put_nowait(message)

    directory = Directory()
    service = OPAService(directory, None, state_store=store)
    service.confirmations = Confirmations(publish, Ed25519PrivateKey.generate(), "smoke", state_store=store)
    agent = ScriptedAgent()
    service.messaging = OPAMessaging(directory, AgentDelivery(agent, enqueue, service),
                                     node="smoke", identities={"alice": "alice"}, local_accounts=["alice", "bob"],
                                     signing_keys={}, peers={}, state_store=store,
                                     transport_config=transport_config("smoke", {}))
    service.bind_session("owner", "alice", "smoke-tool-credential")

    async def call(tool, args):
        return await service.dispatch(session="owner", user="alice", token="smoke-tool-credential",
                                      tool=tool, arguments=args)

    target = await directory.find_account("bob")

    async def ask():
        sent = await call("opa_send", {"to": target, "parts": [{"type": "text", "text": "Review"}]})
        assert sent["status"] == "submitted" and sent["state"] == "waiting_confirmation"
        card = await cards.get()
        assert card["task"] == sent["task"]
        try:
            await service.confirmations.decide(card["id"], "alice", "approve", None, service.accepts_secretary_updates)
        except PermissionError:
            pass
        else:
            raise AssertionError("Requester approved for the recipient")
        await service.confirmations.decide(card["id"], "bob", "approve", None, service.accepts_secretary_updates)
        await updates.get()
        detail = await call("opa_task", {"task": sent["task"]})
        assert detail["state"] == "input_required" and detail["messages"][-1]["kind"] == "update"
        assert "Which version?" in detail["messages"][-1]["parts"][0]["text"] and "Suppress" not in str(detail)
        return sent["task"]

    await service.messaging.transport.start()
    try:
        async with asyncio.timeout(45):
            first = await ask()
            result = await call("opa_send", {"to": target, "task": first, "parts": [{"type": "text", "text": "v2"}]})
            assert result["reply"] == "Reviewed v2"
            assert agent.continued == agent.closed == [f"opa-{first}"]
            second = await ask()
            result = await call("opa_close", {"task": second, "reason": "No longer needed"})
            assert result["state"] == "canceled" and result["peer_notified"]
            assert agent.closed[-1] == f"opa-{second}" and not agent.open
            assert (await call("opa_task", {}))["tasks"] == []
            assert store.verify_audit()
    finally:
        await service.messaging.transport.close()
    print("PASS [secretary tools]: opa_notify; opa_ask; opa_task; same-session continuation; opa_close", flush=True)


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
