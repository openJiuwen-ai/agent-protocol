"""Exercise native Gateway classes with a native E2A double and loopback ARD/Nginx."""
import asyncio
import base64
import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from e2a.agent_models import AgentResponse, AgentResponseChunk

from opa_service.relay import BINDING
from opa_service.state_store import OPAStateStore
from .host import REQUIRES_6FE
from fixtures.network import certificate


class Agent:
    agent_ready = server_ready = socket_connected = True
    connection_generation = 1

    @property
    def generation(self):
        return str(self.connection_generation)

    def __init__(self):
        self.calls, self.answers, self.created, self.deleted = [], [], [], []
        self.next = self.permission = None
        self.ask_owner = False
        self.hold_ack = None
        self.session_permission = False
        self.repeat_card = False

    async def send_request(self, env, **kwargs):
        if env.method == "session.create":
            self.created.append(env.params["create_token"])
            return AgentResponse(request_id=env.request_id, channel_id=env.channel,
                                 payload={"session_id": "native-" + self.created[-1]})
        assert env.method == "session.delete"
        self.deleted.append(env.session_id)
        return AgentResponse(request_id=env.request_id, channel_id=env.channel, payload={})

    async def send_request_stream(self, env):
        self.calls.append(env)
        if self.ask_owner and len(self.calls) == 1:
            event = dict(event_type="chat.client_tool_request", source="client_tool_interrupt",
                         request_id=env.request_id, interrupt_id="i-" + env.request_id,
                         arguments=dict(type="ask", content="Which day?"), tool_name="opa_notify")
        elif self.ask_owner and len(self.calls) == 2:
            assert env.params["source"] == "client_tool_interrupt"
            answer, = env.params["answers"]
            assert answer["request_id"] == self.calls[0].request_id
            assert answer["interrupt_id"] == "i-" + answer["request_id"]
            assert json.loads(answer["result"]["content"][0]["text"])["answer"] == "Friday"
            event = dict(event_type="chat.client_tool_request", source="client_tool_interrupt",
                         request_id=env.request_id, interrupt_id="i-" + env.request_id,
                         arguments=dict(type="ask", content="response"), tool_name="opa_reply")
        elif self.permission and (len(self.calls) == 1 or self.session_permission and "source" not in env.params):
            event = dict(event_type="chat.ask_user_question", source="permission_interrupt",
                         request_id="native-call", interrupt_id="native-interrupt", questions=[dict(
                         card_id="native-call", header="Read", question="Read the proposed file?",
                         tool_payload={"file": "report"}, options=[{"value": opt} for opt in
                         ("allow_once", "session_allow", "reject")])])
            if self.session_permission:
                event.update(tool_name="read_report", tool_args={"file": "report"}, interrupt_id="i-" + env.request_id)
            self.card = event
        elif env.params.get("source") == "permission_interrupt":
            assert env.params["request_id"] == "native-call"
            assert env.params["interrupt_id"] == self.card["interrupt_id"]
            answer, = env.params["answers"]
            assert answer["card_id"] == "native-call"
            assert answer["selected_options"] == [self.permission]
            if self.hold_ack:
                self.hold_ack.set()
                await asyncio.Event().wait()
            event = dict(event_type="chat.client_tool_request", source="client_tool_interrupt",
                         request_id=env.request_id, interrupt_id="i-" + env.request_id,
                         arguments=dict(type="final" if self.answers else "ask", content="response"), tool_name="opa_reply")
            if self.repeat_card:
                event = self.card
        elif "answers" in env.params:
            answer, = env.params["answers"]
            assert answer["interrupt_id"] == "i-" + answer["request_id"]
            self.answers.append(answer)
            event = dict(event_type="chat.final", content="never send as business reply")
        else:
            if env.channel == "ag-ui":
                assert env.params["plugin_names"] == ["opa-collaboration-secretary"]
                name = "opa_reply"
                args = dict(type="ask" if len(self.answers) == 0 else "final", content="response")
            else:
                assert "opa-collaboration-owner" in env.params["plugin_names"]
                name, args = self.next
            event = dict(event_type="chat.client_tool_request", source="client_tool_interrupt",
                         request_id=env.request_id, interrupt_id="i-" + env.request_id,
                         arguments=args, tool_name=name)
        yield AgentResponseChunk(request_id=env.request_id, channel_id=env.channel,
                                 payload=event, is_complete=True)


@pytest.mark.asyncio
@REQUIRES_6FE
@pytest.mark.parametrize("approval", [None, "confirm", "allow_once", "reject", "restart_permission", "restart_confirm",
                                    "restart_notify", "restart_missing", "restart_decided", "restart_inflight", "session", "restart_repeat"])
async def test_gateway_compat_pair(tmp_path, monkeypatch, approval):
    from opa_gateway_plugins.native_gateway import storage, signing_keys
    from opa_gateway_plugins.native_gateway.runtime import OPARuntime
    from opa_gateway_plugins.native_gateway.client import SourcedClient as build_static_client
    from e2a.gateway_normalize import e2a_from_agent_fields

    # A collaboration Gateway must not instantiate any legacy task service.
    monkeypatch.setenv("OPA_DISABLE_LEGACY", "1")
    issuer = certificate(tmp_path, "ca")
    certificate(tmp_path, "server", issuer)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(str(tmp_path / "server"), str(tmp_path / "server.key"))
    keys = {a: Ed25519PrivateKey.generate() for a in ("alice", "bob")}
    sockets, cards, sent = {}, {}, []

    async def connect(req):
        route = "r-" + f"{len(sockets) + 1:032x}"
        ws = web.WebSocketResponse()
        ws.headers["OPA-Route"] = route
        await ws.prepare(req)
        sockets[route] = ws
        async for _ in ws:
            raise AssertionError("uplink must use POST")
        return ws

    async def post(req):
        frame = await req.json()
        sent.append(frame)
        route = req.match_info["route"]
        assert frame["opa-route"].startswith(route + "/")
        await sockets[route].send_json(frame)
        return web.Response(status=201)

    async def lookup(req):
        account = req.query["filter"].split("'")[1]
        return web.json_response({"items": [cards[account]] if account in cards else []})

    app = web.Application()
    app.router.add_get("/opa/v1/relay", connect)
    app.router.add_post("/opa/v1/relay/{route}", post)
    directory = web.Application()
    directory.router.add_get("/ard/v1/agents", lookup)
    runtimes = {}
    relay = TestServer(app)
    await relay.start_server(ssl=tls)
    async with relay, TestServer(directory) as ard:
        url = f"wss://127.0.0.1:{relay.port}/opa/v1/relay"
        monkeypatch.setattr(storage, "registry_credentials", lambda: None)
        monkeypatch.setattr(signing_keys.SigningKeys, "sign",
                            lambda self, identity, data, **kw: keys[identity[-1]].sign(data))
        try:
            for account, key in keys.items():
                db = OPAStateStore(tmp_path / (account + ".db"), encrypt=json.dumps,
                                   decrypt=json.loads, audit_key=b"test")
                monkeypatch.setattr(storage, "state_store", lambda: db)
                config = dict(accounts={"tui": "test", account: "test"}, test_fixtures=True,
                              organization_center_url=f"http://127.0.0.1:{ard.port}",
                              owner=dict(enabled=True, mode="authenticated", identity_mapping={account: account}),
                              mode="collaboration",
                              collaboration=dict(verify_isolation=AsyncMock(return_value=True), profiles={f"{account}/jiuwen@example.org": {
                                  "work": dict(enabled=True, version="1", generation=0)}}, wait_seconds=20, confirm_disclosure=approval in ("confirm", "restart_confirm")),
                              managed_bindings={account: {"organization": "example.org"}},
                              send=dict(node="desktop", relay_url=url, relay_ca_file=str(tmp_path / "ca"),
                                        local_accounts=[account], identities={"tui": account, account: account}))
                if approval == "session":
                    config["collaboration"]["session_tools"] = ["read_report"]
                client = build_static_client("ws://127.0.0.1:9001")
                fake = Agent()
                client.transport.socket = fake
                client.transport._get_for_request = AsyncMock(return_value=fake)
                runtime = OPARuntime(config)
                runtimes[account] = runtime, client, fake
                await runtime.configure(enqueue_message=None)
                runtime.bind_client(client)
                assert runtime.service is runtime.bridge.service
                assert runtime.messaging.delivery is None
                await runtime.start()
                connection = runtime.messaging.transport.relay
                await connection.wait_ready()
                pub = key.public_key().public_bytes(serialization.Encoding.DER,
                                                    serialization.PublicFormat.SubjectPublicKeyInfo)
                cards[account] = dict(identifier=f"urn:air:example.org:agent/{account}/jiuwen", data=dict(
                    name=account, profiles=["work"], supportedInterfaces=[dict(url=url, tenant=connection.tenant(account),
                    protocolVersion="1.0", protocolBinding=BINDING)], capabilities=dict(extensions=[
                        dict(params=dict(messagePublicKey=base64.urlsafe_b64encode(pub).decode().rstrip("=")))])))

            runtime, client, alice = runtimes["alice"]
            bob = runtimes["bob"][2]
            if approval == "session":
                bob.session_permission = True
                bob.permission = "allow_once"
            if approval == "restart_inflight":
                bob.hold_ack = asyncio.Event()
            if approval == "restart_notify":
                bob.ask_owner = True
            bob.repeat_card = approval == "restart_repeat"
            if approval in ("restart_permission", "restart_missing", "restart_decided", "restart_inflight", "restart_repeat"):
                bob.permission = "allow_once"
            if approval in ("allow_once", "reject"):
                bob.permission = approval

            async def invoke(name, **args):
                if name in ("opa_send", "opa_close") and "task" not in args:
                    args.setdefault("profile_id", "work")
                alice.next = name, args
                env = e2a_from_agent_fields(request_id=f"turn-{len(alice.calls)}", channel_id="web",
                    session_id="owner-chat", user_id="alice", req_method="chat.send",
                    params={"query": "work"}, is_stream=True)
                chunks = [chunk async for chunk in runtime.stream(client, env)]
                assert [c.payload["event_type"] for c in chunks] == ["chat.final"]
                answer = alice.answers[-1]["result"]
                assert not answer["is_error"], answer
                return json.loads(answer["content"][0]["text"])

            handlers = {}
            response, push = AsyncMock(), AsyncMock()

            def register(name, handler, *, local_only):
                assert local_only
                handlers[name] = handler

            channel = SimpleNamespace(register_method=register, send_response=response,
                                      send_verified_user_event=push)
            recipient = runtimes["bob"][0]
            recipient.register_web(channel)

            async def web_call(method, params, *, user="bob", ok=True):
                ws = SimpleNamespace(verified_user_id=user, user_id="bob")
                await handlers["opa.owner." + method](ws, "req", params, "chat")
                reply = response.await_args.kwargs
                assert reply["ok"] == ok
                return reply.get("payload")

            async def restart():
                # Freeze workers at the journal boundary before the bridge yields to its monitor.
                await recipient.service.stop()
                await recipient.bridge.stop()
                await recipient.bridge.start()
                relay_conn = recipient.messaging.transport.relay
                await relay_conn.wait_ready()
                cards["bob"]["data"]["supportedInterfaces"][0]["tenant"] = relay_conn.tenant("bob")

            async def send(**kwargs):
                if not approval or ((bob.permission or bob.ask_owner) and bob.calls):
                    return await invoke("opa_send", **kwargs)
                push.reset_mock()
                job = asyncio.create_task(invoke("opa_send", **kwargs))
                try:
                    # A changed event can also acknowledge removal of the last card.
                    observed = 0
                    async with asyncio.timeout(15):
                        while True:
                            while push.await_count == observed:
                                await asyncio.sleep(.02)
                            observed = push.await_count
                            push.assert_awaited_with("bob", "opa.owner.changed", {})
                            items = (await web_call("snapshot", {}))["items"]
                            if items:
                                break
                    await web_call("snapshot", {}, user=None, ok=False)
                    item, = items
                    if bob.ask_owner:
                        assert item["type"] == "ask" and item["content"] == "Which day?"
                    elif bob.permission:
                        scopes = ["once", "session"] if bob.session_permission else ["once"]
                        assert item["type"] == "permission" and item["scopes"] == scopes
                        assert "report" in item["content"] and "native-call" not in str(item)
                    else:
                        assert set(item) == {"interaction_id", "type", "content", "profile_id"}
                        assert item["profile_id"] == "work"
                        assert item["type"] == "confirm"
                        assert "alice/jiuwen@example.org" in item["content"] and "response" in item["content"]
                    if approval in ("restart_confirm", "restart_notify", "restart_permission", "restart_missing", "restart_repeat") and len(bob.calls) == 1:
                        await restart()
                        assert (await web_call("snapshot", {}))["items"] == [item]
                        if approval == "restart_missing":
                            db = recipient.service.db
                            with db.transaction():
                                db.put("native_id", bob.calls[0].session_id, ["another", "session"])
                    params = dict(interaction_id=item["interaction_id"],
                                  decision="decline" if approval == "reject" else "approve")
                    if bob.ask_owner:
                        params = dict(interaction_id=item["interaction_id"], answer="Friday")
                    await web_call("action", params, user="alice", ok=False)
                    if bob.session_permission:
                        params["scope"] = "session"
                    else:
                        await web_call("action", dict(params, decision="approve", scope="session"), ok=False)
                    assert await web_call("action", params) == {"ok": True}
                    if approval in ("restart_decided", "restart_inflight"):
                        lookup = dict(interaction_id=item["interaction_id"])
                        assert (await web_call("status", lookup))["delivery"] == "queued"
                        if approval == "restart_inflight":
                            await asyncio.wait_for(bob.hold_ack.wait(), 2)
                            assert (await web_call("status", lookup))["delivery"] == "dispatching"
                        await restart()
                        if approval == "restart_inflight":
                            assert (await web_call("status", lookup))["delivery"] == "unknown"
                            await web_call("action", params, ok=False)
                            await recipient.service._tick(recipient.bridge.addresses["bob"])
                            await asyncio.sleep(.02)
                            assert len(bob.calls) == 2
                            return await web_call("status", lookup)
                    await web_call("action", params, ok=False)
                    assert await web_call("snapshot", {}) == {"items": []}
                    result = await job
                    if approval.startswith("restart_"):
                        lookup = dict(interaction_id=item["interaction_id"])
                        await web_call("status", lookup, user="alice", ok=False)
                        expected = "failed" if approval == "restart_missing" else "delivered"
                        if bob.repeat_card:
                            expected = "unknown"
                        async with asyncio.timeout(1):
                            while (await web_call("status", lookup))["delivery"] != expected:
                                await asyncio.sleep(.01)
                    return result
                finally:
                    if not job.done():
                        job.cancel()
                        await asyncio.gather(job, return_exceptions=True)

            target = "bob/jiuwen@example.org"
            assert (await invoke("opa_find", exact_match="bob"))["cards"][0]["agent_id"] == target
            if approval is None:
                cards["bob"]["data"]["profiles"] = ["work", "review"]
                page = await invoke("opa_find", exact_match="bob", limit=1)
                assert [c["profile_id"] for c in page["cards"]] == ["work"]
                last = await invoke("opa_find", exact_match="bob", limit=1, cursor=page["next_cursor"])
                assert [c["profile_id"] for c in last["cards"]] == ["review"]
                assert "next_cursor" not in last
            first = await send(to=target, parts="question")
            if approval == "restart_inflight":
                assert first["delivery"] == "unknown"
                assert len(bob.created) == 1
                return
            if bob.repeat_card:
                assert first["status"] == "failed"
                assert len(bob.calls) == 2
                assert len(recipient.service.db.rows("pending")) == 1
                assert await web_call("snapshot", {}) == {"items": []}
                return
            if approval == "restart_missing":
                assert first["status"] == "failed"
                assert len(bob.calls) == 1
                return
            assert first["status"] == "needs_input"
            second = await send(to=target, parts="yes", task=first["task"])
            assert second["status"] == "replied"
            assert second["reply"]["parts"][0]["text"] == "<opa-external>response</opa-external>"
            assert (await invoke("opa_task", task=first["task"]))["state"] == "completed"
            if bob.permission:
                count = sum(env.params.get("source") == "permission_interrupt" for env in bob.calls)
                assert count == (2 if bob.session_permission else 1)
            if bob.session_permission:
                grant, = (await web_call("grants", {}))["items"]
                selector = dict(interaction_id=grant["interaction_id"])
                await web_call("revoke", selector, user="alice", ok=False)
                assert await web_call("revoke", selector) == {"ok": True}
                assert await web_call("grants", {}) == {"items": []}
                assert len([i for i in recipient.service.db.rows("pending") if i.get("grant")]) == 1
            directories = {env.params["cwd"] for env in bob.calls}
            assert len(directories) == 1
            assert all(env.params["workspace_dir"] in directories for env in bob.calls)
            assert len(bob.created) == 1
            assert {env.session_id for env in bob.calls} == {"native-" + bob.created[0]}
            assert await invoke("opa_close", to=target) == {"closed": True}
            assert bob.deleted == ["native-" + bob.created[0]]
            assert all(f["message"]["kind"] == "relay-rpc" for f in sent)
            assert {"opa.send", "opa.event", "opa.task.sync"} <= {f["message"]["rpc"].get("method") for f in sent}
            original = alice.send_request_stream

            async def reconnected(env):
                async for chunk in original(env):
                    alice.connection_generation += 1
                    yield chunk

            alice.send_request_stream = reconnected
            count = len(alice.answers)
            with pytest.raises(PermissionError, match="stale AgentServer"):
                await invoke("opa_find", exact_match="bob")
            assert len(alice.answers) == count
            alice.send_request_stream = original
            assert (await invoke("opa_find", exact_match="bob"))["cards"][0]["agent_id"] == target
            assert runtime.bridge.connection[1] == "2"
            alice.agent_ready = False
            await runtime.bridge.refresh()
            assert not runtime.service.bindings
        finally:
            for runtime, _, _ in runtimes.values():
                await runtime.close()
        assert all(not r.service.running for r, _, _ in runtimes.values())


@pytest.mark.asyncio
@REQUIRES_6FE
async def test_shared_gateway_isolates_connections_workspaces_and_permission_keys(tmp_path, monkeypatch):
    from opa_gateway_plugins.native_gateway import host_client
    from opa_gateway_plugins.gateway import GatewayBridge

    def endpoint(name):
        return SimpleNamespace(opa_connection=(name, "1"), send_sourced_stream=AsyncMock(), server_ready=True,
                               connect=AsyncMock(), disconnect=AsyncMock())
    primary, dedicated = endpoint("main"), endpoint("dedicated")
    managed = {account: dict(organization="example.org") for account in ("alice", "bob")}
    transport = SimpleNamespace(relay=SimpleNamespace(url="wss://relay", connection_route="route"),
                                start=AsyncMock(), close=AsyncMock())
    messaging = SimpleNamespace(local_accounts=list(managed), transport=transport, signer=True)
    store = OPAStateStore(tmp_path / "multi.db", encrypt=json.dumps, decrypt=json.loads, audit_key=b"test")
    monkeypatch.setattr(host_client, "build_static_client", lambda uri: dedicated)
    bridge = GatewayBridge(primary, messaging, store, managed, {}, None, dict(
        agent_servers={"bob": "ws://127.0.0.1:9898"}, session_tools=["read_report"],
        forward_profiles={"bob": ["work"]}), AsyncMock())
    await bridge.start()
    a, b = bridge.addresses.values()
    try:
        assert bridge.clients[a] is primary and bridge.clients[b] is dedicated
        assert bridge.targets == ((b, "work"),)
        assert bridge.service.wait == 90
        assert bridge.service.bindings == {a: "1", b: "1"}
        old = bridge.service.generations[a]
        dedicated.opa_connection = None
        await bridge.refresh()
        assert bridge.service.bindings == {a: "1"}
        dedicated.opa_connection = ("dedicated", "2")
        await bridge.refresh()
        assert bridge.service.bindings == {a: "1", b: "2"}
        assert bridge.service.generations[a] == old
        assert bridge._workspace(a, "s") != bridge._workspace(b, "s")
        assert bridge._workspace(a, "s") != bridge._workspace(a, "other")
        question = dict(options=[dict(value="session_allow")], tool_payload={"file": "a"})
        event = dict(tool_name="read_report", tool_args={"file": "a"}, questions=[question])
        key = bridge._scope_key(event, "target")
        assert key and bridge._scope_key(event, "changed") != key
        assert bridge._scope_key(dict(event, tool_name="write"), "target") is None
        assert bridge._scope_key(dict(event, tool_args={"file": "b"}), "target") is None
        question["tool_payload"] = {"file": "b"}
        assert bridge._scope_key(dict(event, tool_args={"file": "b"}), "target") != key
    finally:
        await bridge.stop()
    dedicated.disconnect.assert_awaited_once()
    primary.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@REQUIRES_6FE
async def test_owner_session_close_requires_verified_successful_deletion():
    from opa_gateway_plugins.native_gateway.client import OwnerClient

    peer = SimpleNamespace(closed=False, verified_user_id="alice")
    bridge = SimpleNamespace(session_ended=AsyncMock(return_value={"closed": True}))
    runtime = SimpleNamespace(bridge=bridge, mapping={"alice": "alice"})
    client = OwnerClient(SimpleNamespace(runtime=runtime, is_enabled=lambda: True,
                                         channel=SimpleNamespace(ws_by_id=lambda key: peer)))
    client.raw = SimpleNamespace(send_request=AsyncMock(return_value=SimpleNamespace(ok=False)))
    request = SimpleNamespace(channel="web", user_id="alice", session_id="chat", method="session.delete",
                              channel_context={"ws_id": "ws"}, params={"session_id": "chat"})
    await client.send_request(request)
    client.raw.send_request.return_value.ok = True
    peer.verified_user_id = "bob"
    await client.send_request(request)
    bridge.session_ended.assert_not_awaited()
    peer.verified_user_id = "alice"
    request.params["session_id"] = "different"
    await client.send_request(request)
    bridge.session_ended.assert_not_awaited()
    request.params["session_id"] = "chat"
    await client.send_request(request)
    bridge.session_ended.assert_awaited_once_with(request, "chat")
