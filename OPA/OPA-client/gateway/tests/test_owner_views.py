import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import pytest

from opa_service.core.ledger import Ledger
from opa_service.core.opa import WireCodec
from opa_gateway_plugins import workspace as wsdata
from opa_gateway_plugins.calendars import CalendarIdentity
from opa_gateway_plugins.gateway import GatewayBridge, OwnerWeb
from opa_gateway_plugins.native_gateway.recovery import register_recovery

AGENT = "alice/desk@example.org"
OWNER = Obj(verified_user_id="alice")


@pytest.fixture
def local(tmp_path):
    ledger = Ledger(Obj(path=tmp_path / "ledger.sqlite", encrypt=json.dumps, decrypt=json.loads), codec=WireCodec())
    ledger.open()
    binding = Obj(expired=False, session_end=2000000000)
    center = Obj(accounts={"alice": AGENT}, sessions={AGENT: binding}, identity=lambda agent: ("alice", "desk"),
                 is_active=Mock(return_value=True))
    service = Obj(db=ledger, clock=lambda: 100, dispatch=AsyncMock(), center=center)
    client = Obj(opa_connection=("worker", "conn"))
    bridge = Obj(clients={AGENT: client}, connections={AGENT: client.opa_connection},
                 service=service, lock=asyncio.Lock())
    bridge.logout = lambda agent: GatewayBridge.logout(bridge, agent)
    runtime = Obj(registry_transport=Obj(center=center, ready=True), bridge=bridge, service=service)
    channel = Obj(register_method=Mock(), send_response=AsyncMock())
    register_recovery(channel, runtime, "alice")
    methods = {c.args[0]: c.args[1] for c in channel.register_method.call_args_list if c.kwargs["local_only"]}

    async def call(ws=OWNER, **params):
        method = "opa.session.view" if "view" in params else "opa.session.recover"
        await methods[method](ws, "id", params, "sid")
        return channel.send_response.call_args.kwargs

    try:
        yield runtime, center, call
    finally:
        ledger.close()


@pytest.mark.asyncio
async def test_two_sessions_and_multiple_turns(local):
    runtime, center, call = local
    db = runtime.service.db
    with db.transaction():
        for cid in ("one", "two", "private"):
            agent = "other" if cid == "private" else AGENT
            for i in range(26 if cid == "one" else 1):
                msg = dict(id=f"{cid}-{i}", seq=i+1, task=cid+"-task", kind="request", to=agent,
                           conversation_id=cid, origin="owner", created_at="2030-06-03T00:00:00Z",
                           profile_id=db.codec.remember("我的名片"), task_deadline="2030-06-04T00:00:00Z",
                           parts=[dict(type="text", text=f"{cid} request {i}"), dict(type="file", bytes="private")],
                           sig="private", **{"from": {"agent": "sender"}})
                db.accept(msg, 0, None)
                db.put("received", ["sender", msg["id"]], dict(msg=msg, receipt="private"))
                task = db.get("in", msg["task"])
                task["state"] = "input_required"
                task["events"].append(dict(kind="update", reply_to=msg["id"], id="reply-"+msg["id"],
                                           parts=[dict(type="text", text=f"answer {i}")], created_at=msg["created_at"]))
                db.put("in", msg["task"], task)
    result = await call(view="secretary")
    assert [s["id"] for s in result["payload"]["sessions"]] == ["two", "one"]
    assert result["payload"]["sessions"][0]["profile"] == "我的名片"
    assert not (await call(view="secretary", conversation="private"))["ok"]
    page = (await call(view="secretary", conversation="one"))["payload"]
    assert len(page["messages"]) == 50 and "private" not in str(page)
    assert page["messages"][-1]["text"] == "answer 25"
    prev = await call(view="secretary", conversation="one", before=page["before"])
    assert [m["text"] for m in prev["payload"]["messages"]] == ["one request 0", "answer 0"]
    assert not (await call(view="secretary", conversation="two", before=page["before"]))["ok"]
    center.sessions[AGENT].expired = True
    assert not (await call(view="secretary"))["ok"]


@pytest.mark.asyncio
async def test_workspace_in_deep_installed_profile(local, tmp_path, monkeypatch):
    runtime, _, call = local
    runtime.user_revision = "v1"
    root = tmp_path.resolve() / "profiles/auto/alice/swarm-a-native/relay-web/gateway/data"
    while len(str(root / "bindings.db")) <= 260:
        root /= "nested-profile"
    monkeypatch.setenv("OPA_WORKSPACE_HOME", str(root))
    identity = CalendarIdentity("example.org", "alice", "desk", "v1")
    folder = Path(__file__).resolve().parents[3] / "examples/meeting/alice/workspace"
    wsdata.publish(identity, folder, expected=wsdata.digest(wsdata.inspect_folder(folder)))
    query = dict(view="calendar", month="2030-07")
    assert await call(**query) == dict(ok=True, payload=dict(configured=True, provider="workspace", events=[]))
    assert not (await call(ws=Obj(verified_user_id="other"), **query))["ok"]


@pytest.mark.asyncio
async def test_plugin_calendar_and_owner_isolation(local, tmp_path, monkeypatch):
    runtime, _, call = local
    runtime.user_revision = "v1"
    monkeypatch.setenv("OPA_WORKSPACE_HOME", str(tmp_path.resolve() / "store"))
    query = dict(view="calendar", month="2030-07")
    assert (await call(**query))["payload"] == {"configured": False}
    identity = CalendarIdentity("example.org","alice","desk","v1")
    folder = Path(__file__).resolve().parents[3]/"examples/meeting/alice/workspace"
    wsdata.publish(identity, folder, expected=wsdata.digest(wsdata.inspect_folder(folder)))
    key = wsdata.state_key(identity,wsdata.binding(identity),"calendar")
    event = dict(id="review",title="Review",organizer="desk",participants=["desk"],
                 start="2030-06-30T23:30:00+08:00",end="2030-07-01T00:30:00+08:00")
    with wsdata.database(True) as db:
        db.execute("INSERT INTO records VALUES (?,1,?)",(key,json.dumps({"events":[event]})))
    payload = (await call(**query))["payload"]
    assert payload["provider"] == "workspace"
    events = payload["events"]
    assert [(e["title"], e["participants"]) for e in events] == [("Review", ["desk"])]
    assert not (await call(**query, owner="desk"))["ok"]
    assert not (await call(**query, path=str(tmp_path)))["ok"]
    assert not (await call(**query, provider="mock"))["ok"]
    assert not (await call(**query, connection="external"))["ok"]
    for ws in [Obj(verified_user_id="bob"), Obj(verified_user_id="alice", is_http_outbound=True)]:
        assert not (await call(ws, **query))["ok"]
        assert not (await call(ws, action="logout"))["ok"]
    runtime.user_revision = "v2"
    assert (await call(**query))["payload"] == {"configured": False}


@pytest.mark.asyncio
async def test_logout_disconnects_without_stopping_worker(local):
    runtime, center, call = local
    runtime.registry_transport.ready = False
    status = (await call())["payload"]
    assert status["userOnline"] and not status["agentOnline"] and status["agent"] == AGENT
    assert not (await call(action="logout", username="alice"))["ok"]

    async def logout(agent):
        center.sessions.pop(agent)
        return False

    center.logout = logout
    status = (await call(action="logout"))["payload"]
    assert not status["userOnline"] and not status["agentOnline"] and not status["logoutConfirmed"]
    assert not runtime.bridge.connections and runtime.bridge.clients[AGENT].opa_connection
    assert runtime.service.dispatch.await_args.args[0] == {"type": "disconnect"}
    assert not (await call(view="secretary"))["ok"]
    assert not (await call(view="calendar", month="2030-07"))["ok"]


@pytest.mark.asyncio
async def test_logged_out_chat_uses_native_stream_only(local):
    runtime, center, _ = local
    center.requires_login = Mock(return_value=True)
    bridge = runtime.bridge
    bridge.web_accounts = {"alice": "alice"}
    bridge.addresses = {"alice": AGENT}

    async def stream(env):
        yield "native"

    bridge.client = Obj(send_request_stream=stream)
    env = Obj(channel="web", user_id="alice", session_id="chat", method="chat.send", params={})
    assert [part async for part in GatewayBridge.stream(bridge, bridge.client, env)] == ["native"]
    env.params = {"plugin_names": ["opa-collaboration-owner"]}
    with pytest.raises(PermissionError):
        await anext(GatewayBridge.stream(bridge, bridge.client, env))


@pytest.mark.asyncio
async def test_logout_also_blocks_pending_approvals(local):
    runtime, center, _ = local
    center.requires_login = Mock(return_value=True)
    channel = Obj(register_method=Mock(), send_response=AsyncMock())
    OwnerWeb(runtime.service, {"alice": AGENT}).register_web(channel)
    for method in channel.register_method.call_args_list:
        await method.args[1](OWNER, "id", {}, "session")
        assert not channel.send_response.call_args.kwargs["ok"]
    runtime.service.dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_workspace_month_exposes_only_public_fields(tmp_path, monkeypatch):
    from opa_gateway_plugins.calendars import calendar_for
    from opa_gateway_plugins.workspace import actions

    monkeypatch.setenv("OPA_WORKSPACE_HOME", str(tmp_path.resolve() / "store"))
    identity = CalendarIdentity("example.org", "alice", "desk", "v1")
    folder = Path(__file__).resolve().parents[3] / "examples/meeting/alice/workspace"
    wsdata.publish(identity, folder, expected=wsdata.digest(wsdata.inspect_folder(folder)))
    calendar = calendar_for(identity)
    event = dict(id="review", title="Review", organizer="desk", participants=["desk"],
                 start="2030-06-30T23:30:00+08:00", end="2030-07-01T00:30:00+08:00")
    previous = dict(event, id="ended", end="2030-07-01T00:00:00+08:00")
    read = Mock(return_value={"events": [previous, dict(event, notes="private")]})
    monkeypatch.setattr(actions, "public_view", read)
    with pytest.raises(ValueError):
        await calendar.month("2030-13")
    read.assert_not_called()
    assert await calendar.month("2030-07") == [event]
    read.assert_called_once_with(identity, wsdata.binding(identity), "month", {"month": "2030-07"})
    read.side_effect = ValueError("private data")
    with pytest.raises(PermissionError, match="^calendar view unavailable$"):
        await calendar.month("2030-07")
