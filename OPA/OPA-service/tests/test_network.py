"""Real mTLS and WSS with isolated Center and Relay protocol fixtures."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest

from cryptography.hazmat.primitives import serialization

from opa_service import Context
from opa_service.core.assembly import build_service
from opa_service.core.center import CenterError
from opa_service.core.protocol import timestamp, validate
from opa_service.core.opa import profile_id
from opa_service.core.ports import NotDelivered
from opa_service.core.relay import RelayTransport

from fixtures.network import A, B, C, NetworkFixture, eventually


class ContractTests(unittest.TestCase):
    def test_relay_examples(self):
        from base64 import urlsafe_b64decode
        import rfc8785
        from opa_service.core.opa import FRAME_VERSION, PROTOCOL_VERSION, WireCodec

        docs = Path(__file__).resolve().parents[2] / "docs"
        keys = {row.split("|")[2].strip(): serialization.load_der_public_key(
                urlsafe_b64decode(row.split("`")[1] + "="))
                for row in (docs / "OPA-center/examples/rpc.md").read_text("utf8").splitlines()
                if "| `MCow" in row}
        self.assertEqual(PROTOCOL_VERSION, "opa3")
        self.assertEqual(PROTOCOL_VERSION, f"opa{FRAME_VERSION}")
        codec = WireCodec()
        parties = ("hdlinyue/linyue-work@bank.example", "hdsunlan/sunlan-work@bank.example")
        for name in ("request", "receipt", "reply"):
            frame = json.loads((docs / f"OPA-relay/examples/{name}.json").read_text("utf8"))
            validate("OPA3Frame", frame)
            self.assertEqual(frame["v"], FRAME_VERSION)
            sig = frame["sig"]
            value = sig.pop("value")
            keys[sig["kid"]].verify(urlsafe_b64decode(value + "=="), b"OPA3-FRAME\n" + rfc8785.dumps(frame))
            original = frame["payload"]
            decoded = codec.payload(original, parties if name == "request" else parties[::-1])
            self.assertEqual(codec.payload(decoded), original)
            if name != "receipt":
                msg = decoded["params"]["message"]
                self.assertEqual(msg["opa"], "2.0")
                sig = msg.pop("sig")
                value = sig.pop("value")
                keys[sig["kid"]].verify(urlsafe_b64decode(value + "=="), codec.signing_input(msg, sig))
                self.assertEqual(codec.name(msg["profile_id"]), "孙岚的信贷秘书")
                with self.assertRaises(PermissionError):
                    codec.payload(original, parties[::-1] if name == "request" else parties)


class NetworkTests(NetworkFixture):
    async def test_https_lease_identity_and_key_policy(self):
        client = self.center("gw-a")
        await client.start()
        self.addAsyncCleanup(client.stop)
        with self.assertRaises(CenterError):
            await client.login(dict(username="alice", password="bad"), "web")
        with self.assertRaises(PermissionError):
            client.attach(A, "e2a")
        await client.login(dict(username="Alice", password="test-only"), "web")
        client.attach(A, "e2a")
        client.route = "r-" + "a" * 32
        self.fail_next = True
        with self.assertRaises(CenterError):
            await client.heartbeat(A, "e2a")
        await client.heartbeat(A, "e2a")
        await client.heartbeat(A, "e2a")
        first, retry, renewal = [p for m, a, p in self.calls if m == "ReportHeartbeat"]
        self.assertEqual(first, retry)
        self.assertNotIn("bindingVersion", first)
        self.assertEqual(set(renewal), {"seq", "sig"})
        self.assertEqual(renewal["seq"], 2)
        client.detach(A, "e2a")
        await client.heartbeat(A, "e2a")
        self.assertEqual(sum(m == "ReportHeartbeat" for m, _, _ in self.calls), 3)
        with self.assertRaises(PermissionError):
            client.signing_identity(A)
        client.attach(A, "new")
        await client.heartbeat(A, "new")
        with self.assertRaises(PermissionError):
            client.signing_identity(A, "e2a")
        for status in ("revoked", "retired"):
            self.status = status
            with self.assertRaises(PermissionError):
                await client.public_key(A, "k1", requester=A)
        client.allow_retired_history = True
        await client.public_key(A, "k1", requester=A, historical=True)
        self.status = "active"
        with self.assertRaises(PermissionError):
            await client.public_key(A, "wrong", requester=A)
        with self.assertRaises(PermissionError):
            await client.resolve(A, "bob/bob-work@other.org", False)

    async def test_cancel_pending_and_relogin_with_new_key(self):
        client = self.center("gw-a")
        await client.start()
        self.addAsyncCleanup(client.stop)
        credentials = dict(username="alice", password="test-only")
        await client.login(credentials, "web")
        first = client.sessions[A].public_key
        await client.login(credentials, "web")
        self.assertNotEqual(client.sessions[A].public_key, first)
        self.assertEqual(self.calls, [("CloseSession", A, {})])
        client.route = "r-" + "a"*32
        client.attach(A, "e2a")
        await client.heartbeat(A, "e2a")
        await client.stop()
        method, agent, params = self.calls[-1]
        self.assertEqual((method, agent, params["seq"]), ("CloseSession", A, 2))
        self.assertIn("sig", params)
        self.assertFalse(self.cards)

    async def test_invalid_frame_and_stale_route_are_dropped(self):
        from copy import deepcopy
        from unittest.mock import AsyncMock
        a = await self.start_peer("gw-a", A)
        b = await self.start_peer("gw-b", B)
        card = await a.center.resolve(A, B, False)
        await a.transport.ping(card, A)
        original = self.frames[0]
        b.transport._serve = AsyncMock()
        await b.transport._incoming(b.transport.socket, json.dumps(original))
        b.transport._serve.assert_not_awaited()
        # Isolate signature and lease checks from replay protection.
        b.transport.seen.clear()
        for field in ("payload", "from", "to"):
            forged = deepcopy(original)
            if field == "payload":
                forged[field]["id"] = "tampered"
            else:
                forged[field]["bindingVersion"] += 1
            await b.transport._incoming(b.transport.socket, json.dumps(forged))
        b.transport._serve.assert_not_awaited()
        await b.transport._incoming(b.transport.socket, json.dumps(original))
        b.transport._serve.assert_awaited_once()

    async def test_signed_transport_roundtrip(self):
        a = await self.start_peer("gw-a", A)
        b = await self.start_peer("gw-b", B)
        page = await a.center.find(A, dict(exact_match="BOB"), ((B, "work"),))
        card, = page["cards"]
        self.assertEqual(card["agent_id"], B)
        self.assertEqual((await a.transport.ping(card, A))["node"], b.center.route)
        request = a.wire.message(A, B, "cnv_test", "request", 1, profile_id="work", task="tsk_test",
                                 origin="owner", task_deadline=timestamp(time.time() + 120),
                                 parts=[dict(type="text", text="hello")])
        receipt = await a.transport.send(card, request)
        self.assertEqual(receipt["request_message_id"], request["id"])
        self.assertEqual(b.received, [(a.center.route, request)])
        reply = b.wire.message(B, A, "cnv_test", "reply", 1, profile_id="work", task="tsk_test",
                               reply_to=request["id"], parts=[dict(type="text", text="ack")])
        destination = await b.center.resolve_route(B, A, "cnv_test")
        await b.transport.send(destination, reply)
        await eventually(lambda: a.received)
        self.assertEqual(a.received, [(b.center.route, reply)])
        auth = a.wire.sign(A, dict(task="tsk_test", agent=A, ts=timestamp(time.time())))
        synced = await a.transport.sync(card, dict(task="tsk_test", after_peer_seq=0, limit=5, auth=auth))
        self.assertEqual(synced["task"], "tsk_test")
        methods = {f["payload"]["method"] for f in self.frames if "method" in f["payload"]}
        self.assertEqual(methods, {"opa.ping", "opa.send", "opa.event", "opa.task.sync"})

    async def test_reconnect_rejects_old_route_and_republishes(self):
        a = await self.start_peer("gw-a", A)
        b = await self.start_peer("gw-b", B)
        stale = await a.center.resolve(A, B, False, "work")
        await self.connections["gw-b"].close()
        await eventually(lambda: b.center.is_active(B, "e2a") and b.center.route != stale["gateway_id"])
        with self.assertRaises(NotDelivered):
            await a.transport.ping(stale, A)
        card = await a.center.resolve(A, B, True, "work")
        self.assertEqual((await a.transport.ping(card, A))["node"], b.center.route)

    async def test_relogin_only_replaces_own_verified_binding(self):
        a = await self.start_peer("gw-a", A)
        first = a.center.signing_identity(A)[1]
        credentials = dict(username="alice", password="test-only")
        self.cards[A]["bindingVersion"] += 1
        with self.assertRaisesRegex(CenterError, "OPA_REBIND_REQUIRED"):
            await a.center.login(credentials, "web2")
        self.cards[A]["bindingVersion"] -= 1
        await a.center.login(credentials, "web2")
        with self.assertRaises(PermissionError):
            a.center.signing_identity(A)
        a.center.attach(A, "new")
        await a.center.heartbeat(A, "new")
        self.assertIsNot(a.center.signing_identity(A)[1], first)

    async def test_hidden_card_and_wrong_gateway_do_not_publish(self):
        a = await self.start_peer("gw-a", A)
        await self.start_peer("gw-b", B)
        card = await a.center.resolve(A, B, False, "work")
        request = a.wire.message(A, B, "cnv_test", "request", 1, profile_id="work", task="tsk_test",
                                 origin="owner", task_deadline=timestamp(time.time() + 120),
                                 parts=[dict(type="text", text="hello")])
        self.blocked.add(B)
        with self.assertRaises(PermissionError):
            await a.transport.send(card, request)
        with self.assertRaises(NotDelivered):
            await a.transport.ping(dict(card, relay_url="wss://other.example/relay"), A)
        with self.assertRaises(ValueError):
            RelayTransport(gateway_id="gw-b", relay_url=self.url, tls=self.tls["gw-b"], center=a.center)
        self.assertFalse(self.frames)


class CollaborationNetworkTests(NetworkFixture):
    async def test_gateway_assembly(self):
        config = self.deployment()
        service = build_service(config, host=SimpleNamespace(), encrypt=json.dumps,
                                decrypt=json.loads, audit_key=b"fixture")
        self.addAsyncCleanup(service.stop)
        await service.start()
        with self.assertRaises(PermissionError):
            await service.dispatch(dict(type="ready"), Context("gateway", A, "e2a"))
        login = dict(type="login", credentials=dict(username="alice", password="test-only"))
        await eventually(lambda: service.transport.ready)
        await service.dispatch(login, Context("login", connection="web"))
        await service.dispatch(dict(type="ready"), Context("gateway", A, "e2a"))
        await eventually(lambda: A in self.cards)
        self.assertTrue((self.root / "state" / "opa-collaboration.sqlite3").exists())
        await service.stop()
        self.assertFalse(service.center.sessions)
        self.assertFalse(service.transport.ready)

        # Opening the provisional standalone deployment must not fork its state.
        old_root = self.root / "previous"
        old_root.mkdir()
        old_db = old_root / "opa-v2.sqlite3"
        old_db.touch()
        config["state_directory"] = old_root
        def assemble():
            return build_service(config, host=SimpleNamespace(), encrypt=json.dumps,
                                 decrypt=json.loads, audit_key=b"fixture")

        previous = assemble()
        self.assertEqual(Path(previous.db.store.path), old_db)
        self.assertFalse((old_root / "opa-collaboration.sqlite3").exists())
        (old_root / "opa-collaboration.sqlite3").touch()
        with self.assertRaisesRegex(ValueError, "ambiguous collaboration databases"):
            assemble()

    async def test_two_gateways_real_wss(self):
        a = await self.service("gw-a")
        b = await self.service("gw-b")
        self.assertEqual(len(self.connections), 2)
        ctx = Context("e2a", A, "e2a", "chat", "owner", "send")
        async def tool(name, call, **args):
            return await a.dispatch(dict(type="tool", tool=name, arguments=args), replace(ctx, call=call))

        first_page = await tool("opa_find", "find", intent="help", limit=2)
        rest = await tool("opa_find", "more", intent="help", limit=2, cursor=first_page["next_cursor"])
        self.assertNotIn("next_cursor", rest)
        self.assertEqual([c["agent_id"] for c in first_page["cards"] + rest["cards"]], [A, B, C])
        restricted = await a.center.find(A, dict(intent="help", limit=1), ((A, "other"), (B, "work")))
        self.assertEqual(restricted["cards"], [first_page["cards"][1]])
        self.blocked.add(C)
        with self.assertRaises(PermissionError):
            await tool("opa_send", "blocked", to=C, profile_id="work", parts="work")
        self.blocked.clear()
        self.assertEqual((await a.transport.ping(first_page["cards"][1], A))["node"], b.center.route)
        first = await tool("opa_send", "1", to=B, profile_id="work", parts="ask")
        self.assertEqual(first["status"], "needs_input")
        self.blocked.update({A, B})
        with self.assertRaises(PermissionError):
            await tool("opa_send", "hidden", to=B, profile_id="work", parts="new")
        with self.assertRaises(PermissionError):
            await tool("opa_send", "hidden-follow", to=B, profile_id="work", parts="yes", task=first["task"])
        self.blocked.clear()
        second = await tool("opa_send", "2", to=B, profile_id="work", parts="yes", task=first["task"])
        self.assertEqual(second["status"], "replied")
        page = await tool("opa_task", "query", task=first["task"])
        self.assertEqual((page["to"], page["profile_id"]), (B, "work"))
        self.assertTrue(page["more"])
        tasks = await tool("opa_task", "list")
        self.assertEqual((tasks["tasks"][0]["to"], tasks["tasks"][0]["profile_id"]), (B, "work"))
        page = await tool("opa_task", "query2", task=first["task"], cursor=1)
        self.assertFalse(page["more"])
        self.assertEqual(page["messages"][0]["message"]["kind"], "reply")
        self.assertTrue((await tool("opa_close", "close", to=B, profile_id="work"))["closed"])
        self.assertEqual((await tool("opa_task", "closed", task=first["task"]))["conversation_state"], "closed")
        routes = {(agent, params["filter"]["name"]) for method, agent, params in self.calls
                  if method == "Query" and params["resource"] == "agent" and "username" in params["filter"]}
        self.assertTrue({(A, "bob-work"), (B, "alice-work")} <= routes)
        self.assertTrue(b.transport.ready)
        methods = {f["payload"].get("method") for f in self.frames}
        self.assertTrue({"opa.ping", "opa.send", "opa.event", "opa.task.sync"} <= methods)

    async def test_remote_owner_close_invalidates_only_the_original_mapping(self):
        a = await self.service("gw-a")
        b = await self.service("gw-b")
        ctx = Context("e2a", A, "e2a", "chat", "owner", "first")
        request = dict(type="tool", tool="opa_send", arguments=dict(to=B, profile_id="work", parts="ask"))
        first = await a.dispatch(request, ctx)
        cid = b.db.rows("inbox")[0]["cid"]
        await b.dispatch(dict(type="close_local", conversation_id=cid), Context("web", B, "w", role="owner"))
        follow = dict(request, arguments=dict(request["arguments"], task=first["task"], parts="more"))
        failed = await a.dispatch(follow, replace(ctx, call="follow"))
        self.assertEqual(failed["error"], dict(reason="conversation_closed", retryable=False))
        self.assertEqual(len(b.db.rows("inbox")), 1)
        page = await a.dispatch(dict(type="tool", tool="opa_task", arguments={"task": first["task"]}),
                                replace(ctx, call="history"))
        self.assertEqual((page["state"], page["conversation_state"]), ("input_required", "closed"))
        await a.dispatch(request, replace(ctx, call="new"))
        self.assertEqual(len(b.db.rows("inbox")), 2)
        self.assertEqual(await a.dispatch(follow, replace(ctx, call="follow")), failed)

    async def test_signed_request_cannot_redirect_reply(self):
        a = await self.service("gw-a")
        b = await self.service("gw-b")
        msg = a.wire.message(A, B, "cnv_test", "request", 1, profile_id="work", task="tsk_test",
                             origin="owner", task_deadline=timestamp(time.time() + 120),
                             parts=[dict(type="text", text="original")])
        with self.assertRaisesRegex(PermissionError, "source mismatch"):
            await b.transport.receive(msg, source_gateway="unrelated-gateway")
        self.assertFalse(b.db.rows("received"))
        self.assertFalse(b.db.rows("turn"))

    async def test_reconnect_and_lost_event(self):
        a = await self.service("gw-a")
        await self.service("gw-b")
        old = self.connections["gw-a"]
        await old.close()
        await eventually(lambda: self.connections.get("gw-a") not in (None, old))
        await eventually(lambda: all(a.center.sessions[x].seq == 2 and a.center.keys[x] for x in (A, C)))
        self.drop_event = True
        ctx = Context("e2a", A, "e2a", "chat", "owner", "send")
        call = asyncio.create_task(a.dispatch(dict(type="tool", tool="opa_send",
                                                   arguments=dict(to=B, profile_id="work", parts="hello")), ctx))
        await eventually(lambda: any(f["payload"].get("method") == "opa.event" for f in self.frames))
        task, = a.db.rows("out")
        page = await a.dispatch(dict(type="tool", tool="opa_task", arguments=dict(task=task["task"])),
                                replace(ctx, call="query"))
        self.assertTrue(page["terminal"])
        self.assertEqual((await call)["status"], "replied")
        pages = [f["payload"]["result"] for f in self.frames if "next_cursor" in f["payload"].get("result", {})]
        self.assertEqual(pages[0]["messages"][0]["peer_seq"], 1)

    async def test_exact_match_is_not_a_substring_or_permission_grant(self):
        a = await self.service("gw-a")
        self.assertEqual(await a.center.find(A, dict(exact_match="ali", limit=1), None), {"cards": []})
        result = await a.center.find(A, dict(exact_match="CAROL", limit=1), None)
        self.assertEqual([c["agent_id"] for c in result["cards"]], [C])
        self.assertEqual(await a.center.find(A, dict(exact_match="carol"), ((A, "work"),)), {"cards": []})
        self.assertNotEqual(profile_id("信贷"), profile_id("信贷部"))
        self.assertNotEqual(profile_id("信贷"), profile_id(profile_id("信贷")))
        validate("ProfileId", profile_id("信贷"))

    async def test_sync_after_restart_preserves_original_card_name(self):
        self.profile_names[B] = "信贷秘书"
        alice, bob = self.root / "alice.db", self.root / "bob.db"
        a = await self.service("gw-a", alice)
        b = await self.service("gw-b", bob)
        ctx = Context("e2a", A, "e2a", "chat", "owner", "first")
        profile = profile_id(self.profile_names[B])
        sent = await a.dispatch(dict(type="tool", tool="opa_send",
                                     arguments=dict(to=B, profile_id=profile, parts="hello")), ctx)
        self.assertEqual(sent["status"], "replied")
        await a.stop()
        await b.stop()
        await eventually(lambda: not self.connections)
        restarted = await self.service("gw-a", alice)
        peer = await self.service("gw-b", bob)
        self.assertEqual(peer.center.codec.name(profile), self.profile_names[B])
        page = await restarted.dispatch(dict(type="tool", tool="opa_task", arguments=dict(task=sent["task"])),
                                        replace(ctx, call="query"))
        self.assertEqual((page["state"], page["profile_id"]), ("completed", profile))
        self.assertEqual(restarted.center.codec.name(profile), self.profile_names[B])
