"""Real mTLS and WSS with isolated Center and Relay protocol fixtures."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import ipaddress
import json
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from opa_service import Context, OPAService
from opa_service.core.center import CenterClient, gateway_tls
from opa_service.core.protocol import Protocol, timestamp, validate
from opa_service.core.opa import profile_id
from opa_service.core.relay import RelayTransport

A, B, C = ("alice/alice-work@example.org", "bob/bob-work@example.org", "carol/carol-work@example.org")


def certificate(root, name, issuer=None):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(subject)
               .issuer_name(issuer[0].subject if issuer else subject)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
               .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True))
    if name == "server":
        builder = builder.add_extension(x509.SubjectAlternativeName(
            [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
    cert = builder.sign(issuer[1] if issuer else key, hashes.SHA256())
    (root / name).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    if issuer:
        (root / (name + ".key")).write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert, key


def peer(request):
    return request.transport.get_extra_info("peercert")["subject"][0][0][1]


async def eventually(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


class NetworkFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name)
        issuer = self.issuer = certificate(root, "ca")
        for name in ("server", "gw-a", "gw-b"):
            certificate(root, name, issuer)
        server_tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(root / "ca"))
        server_tls.verify_mode = ssl.CERT_REQUIRED
        server_tls.load_cert_chain(str(root / "server"), str(root / "server.key"))
        self.tls = {name: gateway_tls(ca=root / "ca", certificate=root / name,
                                     private_key=root / (name + ".key")) for name in ("gw-a", "gw-b")}
        self.agents = {A: "gw-a", B: "gw-b", C: "gw-a"}
        self.keys = {}
        self.connections, self.cards, self.calls, self.frames = {}, {}, [], []
        self.status, self.fail_next, self.drop_event = "active", False, False
        self.blocked = set()
        self.profile_names = {}
        app = web.Application()
        app.router.add_post("/opa/v1/center", self.rpc)
        app.router.add_get("/opa/v1/relay", self.relay)
        app.router.add_post("/opa/v1/relay/{route}", self.publish)
        server = TestServer(app)
        await server.start_server(ssl=server_tls)
        self.addAsyncCleanup(server.close)
        self.url = f"wss://127.0.0.1:{server.port}/opa/v1/relay"
        self.endpoint = f"https://127.0.0.1:{server.port}/opa/v1/center"

    async def rpc(self, request):
        body = await request.json()
        method, params = body["method"], body["params"]
        gateway = peer(request)
        auth = request.headers.get("Authorization")
        validate("Registry" + method + "Params", params)
        if method == "CreateSession" and params.get("purpose") == "management":
            agent, = [a for a in self.agents if a.split("/")[0] == params["username"]]
            if auth or params["password"] != "test-only" or self.agents[agent] != gateway:
                raise web.HTTPUnauthorized()
            result = dict(purpose="management")
            response = web.json_response(dict(id=body["id"], jsonrpc="2.0", result=result))
            response.set_cookie("manage", agent.split("/")[0], secure=True)
            return response
        if "manage" in request.cookies:
            account = request.cookies["manage"]
            agent, = [a for a in self.agents if a.split("/")[0] == account]
            if auth or self.agents[agent] != gateway:
                raise web.HTTPForbidden()
            if method == "Query":
                assert params["filter"] == {"username": account} and params["resource"] == "agent"
                item = self.cards.get(agent, dict(username=account, name=agent.split("/")[1].split("@")[0],
                                                  description="worker", route=None, revision="r1"))
                result = dict(items=[item])
            else:
                assert method == "CloseSession"
                result = dict(closed=True)
            return web.json_response(dict(id=body["id"], jsonrpc="2.0", result=result))
        if method == "CreateSession":
            agent = params["username"] + "/" + params["agents"][0] + "@example.org"
            if auth or params["password"] != "test-only" or self.agents[agent] != gateway:
                raise web.HTTPUnauthorized()
            result = dict(purpose="binding", accessToken="token-" + agent,
                          agents=params["agents"], sessionExpiresAt=timestamp(time.time() + 600))
        else:
            agent = auth.removeprefix("Bearer token-")
            if self.agents[agent] != gateway:
                raise web.HTTPForbidden()
            self.calls.append((method, agent, params))
            name = agent.split("/")[1].split("@")[0]
            if method == "ReportHeartbeat":
                if self.fail_next:
                    self.fail_next = False
                    raise web.HTTPServiceUnavailable()
                if params["seq"] == 1:
                    self.keys[agent] = params["publicKeys"][0]
                old = self.cards.get(agent, {})
                version = old.get("bindingVersion", 0) + int("route" in params)
                self.cards[agent] = dict(username=agent.split("/")[0], name=name, description="worker",
                    route=params.get("route", old.get("route")), bindingVersion=version,
                    keys=[dict(kid="k1", publicKey=self.keys[agent])], expiresAt=timestamp(time.time() + 120))
                result = dict(agents=[name], kids=["k1"], bindingVersion=version,
                              expiresAt=self.cards[agent]["expiresAt"])
            elif method == "CloseSession":
                self.cards.pop(agent, None)
                result = dict(agents=[])
            elif method == "Query":
                filt = params.get("filter", {})
                rows = []
                for address, item in sorted(self.cards.items()):
                    if params["resource"] == "user":
                        item = dict(username=item["username"], enabled=True, displayName="Test",
                                    role="user", defaultAgent=name, permissions=[], revision="r1", userRevision="u1")
                    if params["resource"] == "profile":
                        if address in self.blocked:
                            continue
                        item = dict(item, agent=item["name"], name=self.profile_names.get(address, "work"),
                                    displayName="Work", skills=[])
                        if address == agent:
                            item.update(enabled=True, visible=True, semanticOptIn=False, revision="profile-1")
                    if params["resource"] == "publicKey":
                        item = dict(username=item["username"], agent=item["name"], kid="k1",
                                    publicKey=self.keys[address], status=self.status,
                                    validFrom=timestamp(time.time()-100))
                        if self.status != "active":
                            item["validTo"] = timestamp(time.time()-1)
                    if all(item.get(k) == v for k, v in filt.items() if k != "keyword"):
                        rows.append(item)
                start = int(params.get("cursor", "0"))
                end = start + params.get("limit", 5)
                result = {"items": rows[start:end]}
                if end < len(rows):
                    result["nextCursor"] = str(end)
            else:
                raise web.HTTPBadRequest()
        return web.json_response(dict(id=body["id"], jsonrpc="2.0", result=result))

    async def relay(self, request):
        from uuid import uuid4
        gateway = peer(request)
        ws = web.WebSocketResponse()
        ws.headers["OPA-Route"] = "r-" + uuid4().hex
        await ws.prepare(request)
        self.connections[gateway] = ws
        try:
            async for _ in ws:
                raise AssertionError("WSS is receive-only")
        finally:
            self.connections.pop(gateway, None)
        return ws

    async def publish(self, request):
        frame = await request.json()
        self.frames.append(frame)
        for ws in self.connections.values():
            if ws.headers["OPA-Route"] == request.match_info["route"]:
                if not (self.drop_event and frame["payload"].get("method") == "opa.event"):
                    await ws.send_json(frame)
                return web.Response(status=201)
        return web.Response(status=202)

    def center(self, gateway):
        return CenterClient(endpoint=self.endpoint, gateway_id=gateway, tls=self.tls[gateway],
                            relay_url=self.url, agents=[a for a, g in self.agents.items() if g == gateway])

    async def start_peer(self, gateway, agent):
        center = self.center(gateway)
        await center.start()
        self.addAsyncCleanup(center.stop)
        transport = RelayTransport(gateway_id=gateway, relay_url=self.url, tls=self.tls[gateway],
                                   center=center, backoff=0.05, timeout=3)
        wire = Protocol(center.keys, center, time.time)
        received = []

        async def receive(message, *, source_gateway):
            await wire.verify_message(message, agent)
            received.append((source_gateway, message))
            if message["kind"] == "request":
                return dict(type="receipt", request_message_id=message["id"], receipt="accepted",
                            task_state="working")

        async def page(query, *, source_gateway, expected_recipient):
            assert source_gateway == self.cards[A]["route"] and expected_recipient == B
            await wire.verify(A, query["auth"], requester=B)
            return dict(task=query["task"], state="working", conversation_state="open", messages=[],
                        next_cursor=0, terminal=False, more=False)

        await transport.start(receive, page)
        self.addAsyncCleanup(transport.stop)
        await eventually(lambda: transport.ready)
        await center.login(dict(username=agent.split("/")[0], password="test-only"), "web")
        center.attach(agent, "e2a")
        await center.heartbeat(agent, "e2a")
        transport.on_ready = lambda: center.heartbeat(agent, "e2a")
        # One fixed task between an owner and the "work" Profile for this transport fixture.
        transport.task_cards = lambda *args, **kwargs: (None, "work")
        return SimpleNamespace(center=center, transport=transport, wire=wire, received=received)

    async def service(self, gateway, path=":memory:"):
        center = self.center(gateway)
        transport = RelayTransport(gateway_id=gateway, relay_url=self.url, tls=self.tls[gateway], center=center,
                                   backoff=0.05, timeout=3)

        async def execute(ctx, message):
            kind = "ask" if message["parts"][0]["text"] == "ask" else "final"
            await service.dispatch(dict(type="tool", tool="opa_reply",
                                        arguments=dict(content="answer", type=kind)),
                                   replace(ctx, call="reply-" + ctx.request_id))

        async def close(agent, session):
            pass

        host = SimpleNamespace(run=execute, close=close, authorize=lambda *args: None)
        store = SimpleNamespace(path=path, encrypt=json.dumps, decrypt=json.loads)
        profiles = {a: {profile_id(self.profile_names.get(a, "work")): dict(enabled=True, version="1", generation=0)}
                    for a in center.accounts.values()}
        service = OPAService(center=center, profiles=profiles, host=host, transport=transport, state_store=store,
                             keys=center.keys, page_size=1, wait_seconds=4)
        await service.start()
        self.addAsyncCleanup(service.stop)
        await eventually(lambda: transport.ready)
        for agent in center.accounts.values():
            login = dict(type="login", credentials=dict(username=agent.split("/")[0], password="test-only"))
            identity = await service.dispatch(login, Context("login", connection="web"))
            self.assertEqual(identity["agent_id"], agent)
            self.assertNotIn("accessToken", identity)
            await service.dispatch(dict(type="ready"), Context("gateway", agent, "e2a"))
        return service

    def deployment(self):
        config = dict(organization="example.org", gateway_id="gw-a",
                      gateway_identity=dict(client_cert_file=self.root / "gw-a",
                                            client_key_file=self.root / "gw-a.key"),
                      center=dict(base_url=self.endpoint.removesuffix("/opa/v1/center"),
                                  server_ca_file=self.root / "ca"),
                      relay=dict(url=self.url, server_ca_file=self.root / "ca"),
                      state_directory=self.root / "state",
                      agents={A: {}})
        return config
