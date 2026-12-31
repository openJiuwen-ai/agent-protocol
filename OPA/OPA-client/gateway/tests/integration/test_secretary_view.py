import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from .host import REQUIRES_LEGACY_CHANNELS

from opa_gateway_plugins.native_gateway.secretary_view import PREFIX, SecretaryView
from opa_service.state_store import OPAStateStore


def test_secretary_view_is_persistent_and_member_scoped(tmp_path):
    path = tmp_path / "opa.sqlite3"

    def open_store():
        return OPAStateStore(path, encrypt=json.dumps, decrypt=json.loads, audit_key=b"test-key")

    store = open_store()
    store.save_task("bob", "task", "receiver", "completed", {
        "requester": "alice",
        "secretary_session": "opa-task",
    })
    store.save_task("alice", "task", "requester", "completed", {"target": "bob"})
    for direction, sender, text in (
        ("in", "alice", "Please summarize"),
        ("out", "bob", "Summary\x1b"),
    ):
        store.reserve_message("bob", direction, {
            "from": {"owner": sender}, "id": direction, "task": "task",
            "parts": [{"type": "text", "text": text}],
        })
    view = SecretaryView(open_store(), SimpleNamespace(
        identities={"tui": "bob", "alice-session": "alice"},
        local_accounts={"alice", "bob"},
    ))

    session = PREFIX + "task"
    assert view.sessions(None)[0]["session_id"] == session
    assert view.sessions(None)[0]["read_only"] is True
    assert view.preview(None, session, 30)["preview_messages"][1:] == [
        {"role": "user", "content": "Please summarize"},
        {"role": "assistant", "content": "Summary"},
    ]
    assert view.sessions("alice-session") == []
    assert view.preview("alice-session", session, 30) is None
    assert view.preview("unknown", session, 30) is None


@pytest.mark.asyncio
@REQUIRES_LEGACY_CHANNELS
async def test_tui_protocol_runtime_lists_and_previews_secretary_sessions(monkeypatch):
    from agent_gateway.channel_manager.tui.tui_connect import CliHandlersBindParams, register_cli_handlers
    from agent_gateway.routing import e2a_proxy
    from agent_gateway.app_gateway import GatewayServer, GatewayServerConfig

    runtime = GatewayServer(GatewayServerConfig(path="/tui", channel_id="tui"), None)
    register_cli_handlers(CliHandlersBindParams(
        channel=runtime, agent_client=object(),
    ))
    session = PREFIX + "task"
    runtime.opa_secretary_view = SimpleNamespace(
        sessions=lambda principal: [{"session_id": session, "read_only": True}],
        preview=lambda principal, target, count: {"session_id": target, "preview_messages": []},
    )
    monkeypatch.setattr(e2a_proxy, "fetch_agent_unary", AsyncMock(return_value=(True, {"sessions": []})))
    ws = SimpleNamespace(send=AsyncMock(), closed=False)
    route = runtime.config.routes["/tui"]

    async def request(method, params):
        ws.send.reset_mock()
        await runtime._handle_raw_message(
            ws, json.dumps({"type": "req", "id": "test", "method": method, "params": params}),
            "/tui", route,
        )
        response = json.loads(ws.send.await_args.args[0])
        assert response.get("code") != "INTERNAL_ERROR", response
        return response

    listing = await request("session.list", {})
    assert listing["payload"]["sessions"][0]["session_id"] == session
    preview = await request("session.preview", {"session_id": session})
    assert preview["payload"]["session_id"] == session
    assert (await request("chat.send", {"session_id": session}))["ok"] is False
