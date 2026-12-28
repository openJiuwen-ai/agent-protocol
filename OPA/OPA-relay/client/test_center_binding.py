"""Offline checks for the test receiver's Center binding and raw relay paths."""

import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.serialization import load_der_public_key

from center_binding import Binding, BindingLost
from relay_client import addressed_message, connection_route, receive, relay_endpoint, tenant_route


URL = "https://center.example/opa/v1/center"
RELAY = "wss://relay.example/opa/v1/relay"
A = "r-" + "a" * 32
B = "r-" + "b" * 32
END = "2099-12-21T12:00:00Z"
LOGIN = {"purpose": "binding", "agents": ["bob-work"], "accessToken": "test-token", "sessionExpiresAt": END}
ACTIVE = {"agents": ["bob-work"], "bindingVersion": 1, "expiresAt": END, "kids": ["kid-1"]}
CLOSED = {"agents": []}


def decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class BindingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, OPA_CENTER_PASSWORD="unit-password"))
        self.state = Path(directory)
        self.client = Binding("https://CENTER.example:443/", "Bob", self.state, None)
        self.requests = []

    def expect(self, *replies):
        pending = iter(replies)

        def request(packet, token):
            self.requests.append(packet)
            self.assertEqual(packet["jsonrpc"], "2.0")
            self.assertEqual(token, None if packet["method"] == "CreateSession" else "test-token")
            reply = next(pending, None)
            self.assertIsNotNone(reply, packet["method"])
            if isinstance(reply, Exception):
                raise reply
            envelope = {"jsonrpc": "2.0", "id": packet["id"]}
            if isinstance(reply, str):
                envelope["error"] = {"data": {"errorCode": reply}}
            else:
                envelope["result"] = reply
            return envelope

        self.client._request = request

    def verify(self, index, method, params, *, audience=URL):
        request = self.requests[index]
        self.assertEqual(request["method"], method)
        body = dict(request["params"])
        sig = dict(body.pop("sig"))
        signature = decode(sig.pop("value"))
        self.assertEqual(sig, {"alg": "EdDSA", "kid": "kid-1"})
        self.assertEqual(body, params)
        signed = {"aud": audience, "method": method, "params": params, "sig": sig,
                  "tokenHash": "sha256:" + hashlib.sha256(b"test-token").hexdigest()}
        canonical = json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()
        key = self.requests[1]["params"]["publicKeys"][0]
        load_der_public_key(decode(key)).verify(signature, b"OPA3-CONTROL\n" + canonical)

    async def test_renew_reconnect_and_close_use_one_ordered_sequence(self):
        self.expect(LOGIN, ACTIVE, TimeoutError(), ACTIVE, dict(ACTIVE, bindingVersion=2), CLOSED)
        await self.client.publish(RELAY, f"{A}/bob/desktop")
        self.assertEqual(self.requests[0]["params"], {"username": "bob", "password": "unit-password"})
        first = self.requests[1]["params"]
        self.assertEqual(set(first), {"route", "seq", "publicKeys"})
        self.assertEqual((first["route"], first["seq"]), (A, 1))
        await self.client.renew()
        self.verify(2, "ReportHeartbeat", {"seq": 2})
        self.assertEqual(self.requests[2]["params"], self.requests[3]["params"])
        self.assertNotEqual(self.requests[2]["id"], self.requests[3]["id"])
        await self.client.publish(RELAY, B)
        self.assertEqual(self.client.version, 2)
        self.verify(4, "ReportHeartbeat", {"seq": 3, "route": B})
        await self.client.close()
        self.verify(5, "CloseSession", {"seq": 4})
        self.assertFalse(list(self.state.iterdir()))

    async def test_first_publication_unknown_cancel_before_replaying(self):
        self.expect(LOGIN, TimeoutError(), TimeoutError(), "INVALID_STATE", ACTIVE, CLOSED)
        with self.assertRaises(TimeoutError):
            await self.client.publish(RELAY, A)
        await self.client.close()
        self.assertEqual(self.requests[3]["method"], "CloseSession")
        self.assertEqual(self.requests[3]["params"], {})
        self.assertEqual(self.requests[4]["params"], self.requests[1]["params"])
        self.verify(5, "CloseSession", {"seq": 2})

    async def test_official_port_and_profile_query_share_binding(self):
        origin = "https://opa-ioa.com:9000"
        self.client = Binding(origin, "Bob", self.state, None)
        page = {"items": [{"name": "work", "route": A}], "nextCursor": "page2"}
        self.expect(LOGIN, ACTIVE, page, CLOSED)
        await self.client.publish("wss://opa-ioa.com:9001/opa/v1/relay", A)
        params = {"resource": "profile", "text": "信贷"}
        self.assertEqual(await self.client.query(**params), page)
        self.assertEqual(self.requests[2]["params"], params)
        self.assertEqual(self.requests[2]["method"], "Query")
        await self.client.close()
        self.verify(3, "CloseSession", {"seq": 2}, audience=origin + "/opa/v1/center")

    def test_center_url_and_signed_audience(self):
        for endpoint in ("https://center.example", URL):
            client = Binding(endpoint, "Bob", self.state, None)
            self.assertEqual(client._url, URL)
        for endpoint in ("http://center.example", URL + "?token=x", URL + "/x",
                         "https://user@center.example", "https://center.example/opa/v1/registry"):
            with self.assertRaises(ValueError):
                Binding(endpoint, "Bob", self.state, None)

    async def test_unconfirmed_reconnect_never_republishes_a_dead_route(self):
        self.expect(LOGIN, ACTIVE, TimeoutError(), TimeoutError())
        await self.client.publish(RELAY, A)
        with self.assertRaises(TimeoutError):
            await self.client.publish(RELAY, B)
        with self.assertRaises(BindingLost):
            await self.client.publish(RELAY, A)
        self.assertEqual(len(self.requests), 4)
        self.verify(2, "ReportHeartbeat", {"seq": 2, "route": B})
        self.assertEqual(self.requests[2]["params"], self.requests[3]["params"])

    async def test_lost_wss_prevents_automatic_retry_on_its_route(self):
        self.expect(LOGIN, ACTIVE, TimeoutError())
        await self.client.publish(RELAY, A)
        with self.assertRaises(ConnectionError):
            await self.client.publish(RELAY, B, connected=lambda: len(self.requests) < 3)
        self.assertEqual(len(self.requests), 3)
        self.verify(2, "ReportHeartbeat", {"seq": 2, "route": B})

    async def test_disconnect_after_unconfirmed_renewal_waits_then_resolves_original_seq(self):
        for recovery, seq in ((ACTIVE, 3), ("LEASE_EXPIRED", 2)):
            with self.subTest(recovery=recovery):
                self.requests.clear()
                self.expect(LOGIN, ACTIVE, TimeoutError(), TimeoutError(), recovery,
                            dict(ACTIVE, bindingVersion=2), CLOSED)
                await self.client.publish(RELAY, A)
                with self.assertRaises(TimeoutError):
                    await self.client.renew()
                with patch("center_binding.asyncio.sleep") as wait:
                    await self.client.publish(RELAY, B)
                wait.assert_awaited_once()
                self.assertGreater(wait.await_args.args[0], 0)
                self.assertEqual(self.requests[2]["params"], self.requests[4]["params"])
                self.verify(5, "ReportHeartbeat", {"seq": seq, "route": B})
                await self.client.close()

    async def test_invalid_lease_is_never_announced(self):
        for response in (dict(ACTIVE, kids=[" "]), dict(ACTIVE, agents=[]),
                         dict(ACTIVE, bindingVersion=True), dict(ACTIVE, bindingVersion=0)):
            with self.subTest(response=response):
                self.expect(LOGIN, response)
                with self.assertRaises(BindingLost):
                    await self.client.publish(RELAY, A)
                self.assertIsNone(self.client.version)
                self.client = Binding(URL, "Bob", self.state, None)

    async def test_cancelled_pending_publication_cannot_late_activate(self):
        self.expect(LOGIN, TimeoutError(), TimeoutError(), CLOSED)
        with self.assertRaises(TimeoutError):
            await self.client.publish(RELAY, A)
        await self.client.close()
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(self.requests[-1]["params"], {})
        self.assertIsNone(self.client.version)

    async def test_expired_lease_reuses_rejected_sequence_and_takeover_stops(self):
        self.expect(LOGIN, ACTIVE, "LEASE_EXPIRED", dict(ACTIVE, bindingVersion=2), "BINDING_REPLACED")
        await self.client.publish(RELAY, A)
        with self.assertRaises(ConnectionError):
            await self.client.renew()
        await self.client.publish(RELAY, B)
        self.verify(3, "ReportHeartbeat", {"seq": 2, "route": B})
        with self.assertRaisesRegex(BindingLost, "BINDING_REPLACED"):
            await self.client.renew()
        self.assertEqual(len(self.requests), 5)


    async def test_socket_reconnect_keeps_session_and_ctrl_c_withdraws_before_disconnect(self):
        self.expect(LOGIN, ACTIVE, dict(ACTIVE, bindingVersion=2), CLOSED)
        ready = asyncio.Event()
        routes = iter((A, B))
        disconnected = []

        @asynccontextmanager
        async def subscribe(*args):
            route = next(routes)
            try:
                yield SimpleNamespace(route=route, close_code=None)
            finally:
                disconnected.append((route, self.requests[-1]["method"]))

        async def read(ws, *args):
            if ws.route == B:
                ready.set()
                await asyncio.Future()

        args = SimpleNamespace(url=RELAY, username="bob", agent="bob-work", state=self.state,
                               center=URL, ca=None, auto_reply=None, instance="desktop")
        with patch("center_binding.Binding", return_value=self.client), \
                patch("relay_client.subscribe", subscribe), \
                patch("relay_client.connection_route", lambda ws: ws.route), \
                patch("relay_client.log"), patch("relay_client.read_messages", read):
            receiver = asyncio.create_task(receive(args))
            try:
                await asyncio.wait_for(ready.wait(), 5)
            finally:
                receiver.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await receiver
        self.assertEqual(disconnected, [(A, "ReportHeartbeat"), (B, "CloseSession")])
        self.verify(2, "ReportHeartbeat", {"seq": 2, "route": B})
        self.verify(3, "CloseSession", {"seq": 3})
        self.assertFalse((self.state / "route.json").exists())

    def test_raw_receiver_matches_its_tenant_or_bare_route_only(self):
        tenant = f"{A}/bob/desktop"
        for destination in (A, tenant):
            self.assertEqual(tenant_route(destination), A)
            raw = json.dumps({"opa-route": destination, "message": "test"})
            self.assertEqual(addressed_message(raw, tenant)["message"], "test")
        for destination in (B, A + "/bob/other"):
            raw = json.dumps({"opa-route": destination, "message": "test"})
            self.assertIsNone(addressed_message(raw, tenant))

    def test_receiver_requires_one_valid_route_and_a_trusted_relay_url(self):
        for routes in ([], [A, A], [A, B], [A.upper()], [A + "/path"]):
            headers = SimpleNamespace(get_all=lambda _: routes)
            with self.assertRaises(RuntimeError):
                connection_route(SimpleNamespace(response=SimpleNamespace(headers=headers)))
        self.assertEqual(relay_endpoint(RELAY).path, "/opa/v1/relay")
        for url in ("ws://relay.example/opa/v1/relay", RELAY + "?x=1", RELAY + "/",
                    "wss://user:pass@relay.example/opa/v1/relay", "wss://relay.example/other"):
            with self.assertRaises(ValueError):
                relay_endpoint(url)


if __name__ == "__main__":
    unittest.main()
