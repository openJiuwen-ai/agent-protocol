"""Application extensions work on both hosts. Static streams require the newer SDK."""
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.fernet import Fernet

from fixtures import network
from .host import REQUIRES_6FE


class ExtensionTest(network.NetworkFixture):
    @REQUIRES_6FE
    async def test_static_stream_returns_payload_without_route_identity(self):
        from contextlib import asynccontextmanager
        from copy import deepcopy
        from opa_gateway_plugins.native_gateway.host_client import StaticAgentClient
        from e2a.models import E2AEnvelope

        env = E2AEnvelope(method="chat.send", request_id="req", channel="web", is_stream=True,
                          session_id="s", user_id="alice", params={"user_id": "bob"})
        expected = deepcopy(env)
        target = object()
        payload = {"text": "reply"}

        @asynccontextmanager
        async def resolve(request):
            yield SimpleNamespace(targets=[target])

        async def stream(actual, envelope):
            self.assertIs(actual, target)
            # The split Gateway copies the envelope at dispatch. Verify every
            # field, including the authenticated user and the original params.
            self.assertEqual(envelope, expected)
            yield SimpleNamespace(payload=payload, target=target)

        client = StaticAgentClient(Mock(), SimpleNamespace(resolve=resolve),
                                   SimpleNamespace(send_request_stream=stream))
        self.assertEqual([item async for item in client.send_request_stream(env)], [payload])
        self.assertEqual(env, expected)

    @REQUIRES_6FE
    async def test_native_extension(self):
        from agent_gateway.extensions.loader import ExtensionLoader
        from agent_gateway.extensions.registry import ExtensionRegistry
        from opa_gateway_plugins import gateway
        config = self.deployment()
        key, audit = self.root / "state.key", self.root / "audit.key"
        key.write_bytes(Fernet.generate_key())
        audit.write_bytes(os.urandom(32))
        config.update(enabled=True, verified_owners={"alice": network.A},
                      state_key_file=key, audit_key_file=audit)
        registry = ExtensionRegistry(Mock(), {"gateway": {"opa": config}}, logging.getLogger())
        root = Path(gateway.__file__).parent / "gateway_app"
        loader = ExtensionLoader(registry)
        loader.add_search_path(root.parent)
        self.assertIn(root, loader.discover_extension_roots())
        plugin, = await loader.load_extension(root)
        self.assertEqual(plugin.metadata.id, "opa")
        self.addAsyncCleanup(plugin.shutdown)
        self.assertTrue(plugin.is_enabled())
        methods = {}
        def register(name, handler, *, local_only):
            self.assertTrue(local_only)
            self.assertNotIn(name, methods)
            methods[name] = handler
        channel = SimpleNamespace(register_method=register, send_response=AsyncMock(), send_event=AsyncMock(),
                                  on_connect=Mock(), on_disconnect=Mock())
        client = object()
        for _ in range(2):
            registry.bind_application_plugins(channel, agent_client=client)
        self.assertIs(plugin.agent_client, client)
        self.assertFalse(plugin.service.bindings)
        self.assertEqual(len(methods), 5)
        ws = SimpleNamespace(verified_user_id="alice")
        other = SimpleNamespace(verified_user_id=None)
        await methods["opa.owner.snapshot"](ws, "before-login", {}, None)
        self.assertFalse(channel.send_response.await_args.kwargs["ok"])
        await network.eventually(lambda: plugin.service.transport.ready)
        await plugin.service.center.login(dict(username="alice", password="test-only"), "web")
        for peer in [ws, other]:
            await channel.on_connect.call_args.args[0](peer)
            await methods["opa.owner.snapshot"](peer, "1", {}, None)
            self.assertEqual(channel.send_response.await_args.kwargs["ok"], peer is ws)
        plugin.service.db.pending_changes.add(network.A)
        await plugin.web.flush()
        channel.send_event.assert_awaited_once_with(ws, "opa.owner.changed", {})
        await channel.on_disconnect.call_args.args[0](ws, [])
        self.assertFalse(plugin.web.peers)
        await plugin.shutdown()
        self.assertFalse(plugin.is_enabled())
