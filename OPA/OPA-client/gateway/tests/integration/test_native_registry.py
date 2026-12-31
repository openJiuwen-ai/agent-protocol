"""Native Gateway startup against the isolated service registry."""
import asyncio
import json
import os
import unittest
from types import SimpleNamespace

from fixtures.network import A, NetworkFixture


class NativeRegistryTests(NetworkFixture):
    @unittest.skipUnless(os.environ.get("OPA_NATIVE_SDK_TEST"), "requires native Gateway SDK")
    async def test_personal_login_publishes_before_querying_binding(self):
        from unittest.mock import AsyncMock, patch
        from agent_gateway.auth import session_store
        from opa_gateway_plugins.native_gateway import personal_login, storage

        settings = dict(enabled=True, mode="collaboration", personal_web=True, adapter="extensions_v2",
                        web_account_login=True, organization="example.org", organization_center_url=self.endpoint,
                        organization_center_ca_file=None, send=dict(relay_url=self.url))
        peer = SimpleNamespace(verified_user_id="local", _jiuwen_ws_id="browser", closed=False)
        target = SimpleNamespace(endpoint="ws://127.0.0.1:1")
        worker = SimpleNamespace(target=target, opa_connection=(target, "connection"),
                                 refresh_opa_readiness=AsyncMock(), send_sourced_stream=AsyncMock())
        web = personal_login.PersonalLogin(settings, "local")
        web.channel = SimpleNamespace(ws_by_id=lambda key: peer, clients=[])
        web.bind_client(worker)
        # Only initial Web discovery is stubbed. The business login, lease and
        # publication check go over HTTPS and the route comes from a WSS Relay.
        env = dict(OPA_BINDING_KEY="local-test"*6, OPA_BINDING_MODE="e2a", OPA_LOCAL_ACCOUNT="local",
                   OPA_WORKSPACE_HOME=str(self.root / "private"))
        with (patch.dict(os.environ, env), patch.object(session_store, "auth_dir", return_value=self.root),
              patch.object(storage, "auth_dir", return_value=self.root),
              patch.object(personal_login, "discover", AsyncMock(return_value=(A, "u1", ["work"]))),
              patch("ssl.create_default_context", return_value=self.tls["gw-a"])):
            await web.start()
            try:
                async with asyncio.timeout(10):
                    await web.login("alice", "test-only", peer)
                self.assertTrue(web.status()["agentOnline"])
                self.assertIn(A, self.cards)
                events = [(method, params.get("resource")) for method, addr, params in self.calls if addr == A]
                self.assertEqual(events[:3], [("ReportHeartbeat", None), ("Query", "user"), ("Query", "agent")])
                self.assertTrue(await web.logout())
                self.assertNotIn(A, self.cards)
            finally:
                await web.close()

    @unittest.skipUnless(os.environ.get("OPA_NATIVE_SDK_TEST"), "requires native Gateway SDK")
    async def test_native_collaboration_runtime_uses_registry(self):
        from unittest.mock import patch, AsyncMock
        from opa_gateway_plugins.native_gateway.runtime import OPARuntime
        from opa_gateway_plugins.native_gateway import storage
        from opa_service.state_store import OPAStateStore

        store = OPAStateStore(self.root / "sdk.db", encrypt=json.dumps, decrypt=json.loads, audit_key=b"test")
        config = dict(accounts={"tui": "test", "alice": "test"}, mode="collaboration", acceptance_ready=True,
                      owner=dict(enabled=True, mode="authenticated", identity_mapping={"alice": "alice"}),
                      organization_center_url=self.endpoint.removesuffix("/opa/v1/center"),
                      managed_bindings={"alice": dict(agent="alice-work", organization="example.org")},
                      send=dict(node="gateway-alice", local_accounts=["alice"], relay_url=self.url,
                                identities={"tui": "alice", "alice": "alice"}))
        with self.assertRaisesRegex(ValueError, "loopback"):
            await OPARuntime(dict(config, test_fixtures=True)).configure(enqueue_message=None)
        with self.assertRaisesRegex(ValueError, "JSON-RPC"):
            await OPARuntime(dict(config, registry_protocol="ard")).configure(enqueue_message=None)
        runtime = OPARuntime(config)
        env = dict(OPA_INSTANCE_PASSWORD="test-only", AGENT_GATEWAY_CONFIG_DIR=str(self.root))
        with (patch.object(storage, "state_store", return_value=store),
              patch("ssl.create_default_context", return_value=self.tls["gw-a"]),
              patch("opa_gateway_plugins.native_gateway.runtime.os", SimpleNamespace(environ=env))):
            await runtime.configure(enqueue_message=None)
            try:
                worker = SimpleNamespace(opa_connection=None, send_sourced_stream=AsyncMock())
                runtime.bind_client(worker)
                async with asyncio.timeout(6), asyncio.TaskGroup() as group:
                    startup = group.create_task(runtime.start())
                    await runtime.registry_transport.connected.wait()
                    self.assertFalse(runtime.service.center.sessions)
                    self.assertFalse(self.cards)
                    worker.opa_connection = ("server", "1")
                    await startup
                self.assertNotIn("OPA_INSTANCE_PASSWORD", env)
                self.assertIsNone(runtime.lease_heartbeat)
                self.assertEqual(runtime.bridge.addresses, {"alice": A})
                self.assertEqual((self.root / "opa-ready").read_text(),
                                 self.cards[A]["route"] + "/alice/gateway-alice")
            finally:
                await runtime.close()
        self.assertFalse(self.cards)
