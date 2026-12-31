"""Check session release independently of the Gateway installation."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase


class NativeReleaseTests(IsolatedAsyncioTestCase):
    async def test_reconcile_only_confirmed_session_absence(self):
        from opa_gateway_plugins.gateway import GatewayBridge
        client = SimpleNamespace(opa_connection=("host", "generation"))
        async def send(request, **kwargs):
            self.assertEqual(request.method, "session.delete")
            self.assertEqual(request.params["session_id"], "secretary")
            return SimpleNamespace(request_id=request.request_id, ok=ok, payload=payload)
        client.send_request = send
        bridge = GatewayBridge.__new__(GatewayBridge)
        bridge.clients = {"a": client}
        bridge.connections = {"a": client.opa_connection}
        bridge.directory = SimpleNamespace(account=lambda agent: agent)
        bridge._target_id = str
        bridge.service = SimpleNamespace(db=SimpleNamespace(get=lambda kind, key:
            dict(session="secretary", target="host") if kind == "native" else ["a", "local"]))
        ok = False
        payload = dict(code="NOT_FOUND", error="session not found")
        await bridge.close("a", "local")
        for ok, payload in [(False, dict(code="NOT_FOUND", error="project not found")),
                            (False, dict(code="FORBIDDEN", error="session not found")),
                            (True, dict(finalizing=True)), (True, dict(stop_pending=True))]:
            with self.assertRaises(RuntimeError):
                await bridge.close("a", "local")
        ok, payload = True, dict(session_id="wrong")
        with self.assertRaises(PermissionError):
            await bridge.close("a", "local")
