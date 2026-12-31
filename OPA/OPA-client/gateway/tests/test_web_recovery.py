from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import pytest

from opa_gateway_plugins.native_gateway.recovery import register_recovery


@pytest.mark.asyncio
async def test_owner_recovery():
    channel = Obj(register_method=Mock(), send_response=AsyncMock())
    client = Obj(opa_connection=("worker", "current"))
    session = Obj(expired=True, session_end=100)
    center = Obj(accounts={"alice": "agent"}, sessions={"agent": session}, is_active=Mock(return_value=True))
    transport = Obj(center=center, ready=True)
    service = Obj(dispatch=AsyncMock())
    runtime = Obj(registry_transport=transport, bridge=Obj(clients={"agent": client}), service=service)
    register_recovery(channel, runtime, "alice")
    method, handler = channel.register_method.call_args.args
    assert method == "opa.session.recover" and channel.register_method.call_args.kwargs["local_only"]

    async def call(ws, **params):
        await handler(ws, "id", params, "session")
        return channel.send_response.call_args.kwargs

    ws = Obj(verified_user_id="alice")
    assert not (await call(Obj(verified_user_id="bob"), password="x"))["ok"]
    assert not (await call(ws, username="bob", password="x"))["ok"]
    assert not (await call(Obj(verified_user_id="alice", is_http_outbound=True), password="x"))["ok"]
    transport.ready = False
    assert (await call(ws, password="x"))["payload"]["state"] == "disconnected"
    service.dispatch.assert_not_called()
    transport.ready = True
    assert (await call(ws))["payload"]["state"] == "login_required"
    service.dispatch.side_effect = ValueError("private detail")
    assert (await call(ws, password="bad")) == dict(ok=False, error="login_failed")

    async def login(request, context):
        assert request["credentials"] == dict(username="alice", password="test")
        assert context.connection == "current"
        session.expired = False

    service.dispatch.side_effect = login
    assert (await call(ws, password="test"))["payload"]["state"] == "online"
    await call(ws, password="duplicate")
    assert service.dispatch.await_count == 2


@pytest.mark.asyncio
async def test_worker_registration_waits_for_web_login():
    from opa_gateway_plugins.gateway import GatewayBridge

    center = Obj(requires_login=Mock(side_effect=[True, False]))
    service = Obj(center=center, dispatch=AsyncMock())
    bridge = Obj(connections={}, endpoints={}, service=service)
    client = Obj(opa_connection=("worker", "current"))

    await GatewayBridge._refresh_agent(bridge, "agent", client)
    service.dispatch.assert_not_awaited()
    assert not bridge.connections

    await GatewayBridge._refresh_agent(bridge, "agent", client)
    service.dispatch.assert_awaited_once()
    assert service.dispatch.await_args.args[0] == {"type": "ready"}
    assert bridge.connections["agent"] == client.opa_connection
