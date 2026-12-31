from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from opa_gateway_plugins.e2a import LegacyOPAStream, SOURCE


@pytest.mark.asyncio
async def test_gateway_owner_connects_to_fixed_worker():
    """Both Gateway layouts must assemble a concrete client and accept the Worker ack."""
    pytest.importorskip("agent_gateway.southbound.orchestration")
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from opa_gateway_plugins.native_gateway.client import OwnerClient

    async def worker(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json(dict(type="event", event="connection.ack", payload=dict(readiness="AGENT_READY")))
        async for _ in ws:
            pass
        return ws

    app = web.Application()
    app.router.add_get("/", worker)
    client = OwnerClient(SimpleNamespace(runtime=None))
    async with TestServer(app) as server:
        try:
            await client.connect(f"ws://127.0.0.1:{server.port}/")
            assert client.server_ready and client.agent_ready and client.raw.opa_connection
        finally:
            await client.disconnect()
        assert client.raw.opa_connection is None


@pytest.mark.parametrize("version", ["0.2.9", "0.2.11"])
def test_native_secretary_keeps_inbound_separate_from_role_instructions(monkeypatch, version):
    monkeypatch.setenv("OPA_JIUWENSWARM_VERSION", version)
    service = Mock()
    service.allows_commands = Mock(return_value=True)
    env = SimpleNamespace(channel="ag-ui", session_id="session",
                          params={"query": "original invitation", "client_tools": [{"name": "unsafe"}]})
    bound = LegacyOPAStream(service, {})._prepare_skill(env, "bob", "token")
    assert bound.params["query"] == env.params["query"]
    if version == "0.2.9":
        assert "client_tools" not in bound.params
        assert set(bound.params["plugin_names"]) == {
            "opa-secretary-opa-ask", "opa-secretary-opa-notify", "opa-secretary-opa-close",
            "opa-secretary-run-skill-command"}
        return
    assert {t["name"] for t in bound.params["client_tools"]} == {
        "opa_ask", "opa_notify", "opa_close", "run_skill_command"}


def test_secretary_binds_original_request_before_adding_verified_guide():
    service = SimpleNamespace(allows_commands=Mock(return_value=True), bind_request=Mock(),
                              command_guide=Mock(return_value="Trusted command guide"))
    env = SimpleNamespace(channel="ag-ui", session_id="session", params={"query": "original"})
    bound = LegacyOPAStream(service, {})._prepare_skill(env, "bob", "token")
    service.bind_request.assert_called_once_with("session", "bob", "token", "original")
    assert bound.params["query"] == "Trusted command guide\n\noriginal"
    assert env.params == {"query": "original"}
    service.allows_commands.return_value = False
    assert LegacyOPAStream(service, {})._prepare_skill(env, "bob", "token").params["query"] == "original"
    service.command_guide.assert_called_once_with("session", "bob", "token")


@pytest.mark.asyncio
async def test_native_owner_uses_gateway_identity_and_resumes_original_interrupt():
    service = Mock()
    service.dispatch = AsyncMock(return_value={"agent": None})
    call = {"interrupt_id": "interrupt", "request_id": "call"}
    requests = []

    async def stream(env):
        requests.append(env)
        if len(requests) == 1:
            events = [
                {**call, "event_type": "chat.client_tool_request", "source": SOURCE,
                 "tool_name": "opa_find", "arguments": {"name": "bob"}},
                {"request_id": env.request_id, "event_type": "execution.status",
                 "state": "waiting_client_tools", "pending_client_tools": [call]},
            ]
        else:
            events = [{"event_type": "chat.final"}]
        for index, event in enumerate(events):
            yield SimpleNamespace(payload=event, is_complete=index == len(events) - 1)

    env = SimpleNamespace(method="chat.send", channel="web", user_id="alice", session_id="session",
                          request_id="turn", params={"query": "find bob"})
    bridge = LegacyOPAStream(service, {"alice": "gateway-secret"}, native_owner=True)
    chunks = [chunk async for chunk in bridge.stream(SimpleNamespace(send_request_stream=stream), env)]
    assert [chunk.payload["event_type"] for chunk in chunks] == ["chat.final"]
    assert requests[0].params == {"query": "find bob", "plugin_names": ["opa-owner"]}
    assert requests[1].session_id == "session"
    answer, = requests[1].params["answers"]
    assert all(answer[key] == value for key, value in call.items())
    service.dispatch.assert_awaited_once_with(session="session", user="alice", token="gateway-secret",
                                              tool="opa_find", arguments={"name": "bob"}, on_pending=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("plugins", [False, True])
async def test_application_secretary_waits_for_acceptance_and_preserves_tools_on_resume(monkeypatch, plugins):
    if plugins:
        monkeypatch.setenv("OPA_JIUWENSWARM_VERSION", "0.2.9")
    else:
        monkeypatch.delenv("OPA_JIUWENSWARM_VERSION", raising=False)
    service = Mock()
    service.dispatch = AsyncMock(return_value={"sent": True})
    accepted = Mock()
    requests = []
    call = {"interrupt_id": "i1", "request_id": "c1"}

    async def stream(env):
        requests.append(env)
        assert env.channel == "ag-ui"
        assert "opa_credential" not in env.params
        if plugins:
            assert set(env.params["plugin_names"]) == {"opa-secretary-opa-notify", "opa-secretary-opa-ask",
                                                       "opa-secretary-opa-close"}
            assert "client_tools" not in env.params
        else:
            assert {tool["name"] for tool in env.params["client_tools"]} == {"opa_notify", "opa_ask", "opa_close"}
        if len(requests) == 1:
            if not plugins:
                yield SimpleNamespace(payload={"event_type": "runtime.preparing"}, is_complete=False)
                accepted.assert_not_called()
            events = [
                {"event_type": "execution.status", "request_id": env.request_id, "state": "accepted"},
                {"event_type": "chat.client_tool_request", **call, "source": SOURCE,
                 "tool_name": "opa_ask", "arguments": {"question": "Which date?"}},
                {"event_type": "execution.status", "request_id": env.request_id, "state": "waiting_client_tools",
                 "pending_client_tools": [call]},
            ]
        else:
            events = [{"event_type": "execution.status", "request_id": env.request_id, "state": "completed"}]
        if plugins and len(requests) == 1:
            events = events[1:2]
        for index, event in enumerate(events):
            yield SimpleNamespace(payload=event, is_complete=index == len(events) - 1)

    env = SimpleNamespace(method="chat.send", channel="opa", user_id="bob", session_id="opa-task1",
                          request_id="turn", params={"query": "Schedule the meeting"})
    bridge = LegacyOPAStream(service, {})
    chunks = [chunk async for chunk in bridge.stream_application_secretary(
        SimpleNamespace(send_request_stream=stream), env, task_id="task1", on_accept=accepted,
    )]
    assert chunks[-1].payload["state"] == "completed"
    accepted.assert_called_once_with()
    assert service.dispatch.await_args.kwargs["user"] == "bob"
    assert requests[1].params["answers"][0]["request_id"] == "c1"
    service.unbind_secretary.assert_called_once_with("opa-task1", "bob")


def test_legacy_owner_transport_is_rejected():
    with pytest.raises(ValueError, match="Only native"):
        LegacyOPAStream(Mock(), {}, native_owner=False)


@pytest.mark.asyncio
async def test_legacy_secretary_method_is_rejected():
    env = SimpleNamespace(method="newSecretarySession", channel="opa", user_id="bob",
                          session_id="old", request_id="turn", params={})
    with pytest.raises(ValueError, match="native AG-UI"):
        async for _ in LegacyOPAStream(Mock(), {}).stream_secretary(Mock(), env, task_id="task"):
            pass

@pytest.mark.asyncio
@pytest.mark.parametrize("uid,allowed", [("u", True), ("alice1", False), ("", False), ("other", False)])
async def test_web_mapping_preserves_plugins(uid, allowed):
    sent = []
    service = Mock()

    async def stream(env):
        sent.append(env)
        yield SimpleNamespace(payload={"event_type": "chat.final"}, is_complete=True)

    bridge = LegacyOPAStream(service, {"alice1": "opaque", "tui": "local"}, web_accounts={"u": "alice1"})
    env = SimpleNamespace(method="chat.send", channel="web", user_id=uid, session_id="session",
                          request_id="turn", params={"plugin_names": ["agent-memory-plugin"]})
    async for _ in bridge.stream(SimpleNamespace(send_request_stream=stream), env):
        pass
    assert sent[0].params["plugin_names"] == ["agent-memory-plugin"] + (["opa-owner"] if allowed else [])
    assert env.params["plugin_names"] == ["agent-memory-plugin"]
    if allowed:
        service.bind_session.assert_called_once_with("session", "u", "opaque")
    else:
        service.bind_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("requested,expected", [(30000, 15000), (0, 0), (30001, 30001), (True, True)])
async def test_native_send_bounds_only_valid_waits(requested, expected):
    service = Mock()
    service.dispatch = AsyncMock(return_value={"status": "submitted", "task": "t"})
    args = {"task": "t", "wait_ms": requested}

    async def stream(env):
        if "answers" not in env.params:
            yield SimpleNamespace(payload={
                "event_type": "chat.client_tool_request", "source": SOURCE, "tool_name": "opa_send",
                "interrupt_id": "i", "request_id": "r", "arguments": args,
            }, is_complete=True)

    env = SimpleNamespace(method="chat.send", channel="web", user_id="alice", session_id="s",
                          request_id="turn", params={})
    bridge = LegacyOPAStream(service, {"alice": "token"})
    assert not [chunk async for chunk in bridge.stream(SimpleNamespace(send_request_stream=stream), env)]
    assert service.dispatch.await_args.kwargs["arguments"] == {"task": "t", "wait_ms": expected}
    assert args["wait_ms"] == requested


@pytest.mark.asyncio
async def test_native_batch_resumes_without_waiting_for_remote_model_turns():
    service = Mock()
    service.dispatch = AsyncMock(return_value={"status": "submitted"})
    calls = [{"to": "bob"}, {"to": "carol", "wait_ms": 30000}]

    async def stream(env):
        if "answers" in env.params:
            assert [a["request_id"] for a in env.params["answers"]] == ["bob", "carol"]
            return
        for args in calls:
            yield SimpleNamespace(payload={
                "event_type": "chat.client_tool_request", "source": SOURCE, "tool_name": "opa_send",
                "interrupt_id": "i", "request_id": args["to"], "arguments": args,
            }, is_complete=args is calls[-1])

    env = SimpleNamespace(method="chat.send", channel="web", user_id="alice", session_id="s",
                          request_id="turn", params={})
    bridge = LegacyOPAStream(service, {"alice": "token"})
    assert not [chunk async for chunk in bridge.stream(SimpleNamespace(send_request_stream=stream), env)]
    assert [c.kwargs["arguments"] for c in service.dispatch.await_args_list] == [
        dict(args, wait_ms=0) for args in calls]
    assert "wait_ms" not in calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["duplicate", "source", "mismatch", "foreign", "failed"])
async def test_reject_invalid_secretary_batch(case):
    service = Mock()
    service.dispatch = AsyncMock()
    call = {"interrupt_id": "i", "request_id": "r"}
    async def stream(env):
        def chunk(event, **fields):
            return SimpleNamespace(payload=dict(event_type=event, **fields), is_complete=False)
        msg = chunk("chat.client_tool_request", source="wrong" if case == "source" else SOURCE,
                    tool_name="opa_ask", arguments={"question": "hello"}, **call)
        yield msg
        if case == "duplicate":
            yield msg
        if case == "foreign":
            yield chunk("chat.client_tool_request", tool_name="other")
        yield chunk("execution.status", state="failed" if case == "failed" else "waiting_client_tools",
                    request_id=env.request_id, pending_client_tools=[] if case == "mismatch" else [call])
    env = SimpleNamespace(method="chat.send", channel="ag-ui", user_id="bob", session_id="one",
                          request_id="turn", params={"query": "原始请求"})
    with pytest.raises((ValueError, RuntimeError)):
        async for _ in LegacyOPAStream(service, {}).stream_secretary(
                SimpleNamespace(send_request_stream=stream), env, task_id="t"):
            pass
    service.dispatch.assert_not_called()
    service.unbind_secretary.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["下周再说", "乙 / 甲？", "Carol (carol)", "11:00 以后均可"])
async def test_direct_owner_preserves_native_answer_and_only_dispatches_model_calls(label):
    service = Mock()
    service.allows_commands = Mock(return_value=True)
    service.dispatch = AsyncMock(return_value={"ok": True})
    question = dict(event_type="chat.ask_user_question", source="ask_user_interrupt", request_id="call",
                    interrupt_id="pause", questions=[dict(question="Who?", multi_select=True,
                                                         options=[{"label": label}])])
    params = {"query": "", "source": "ask_user_interrupt", "request_id": "call", "interrupt_id": "pause",
              "answers": [{"question": "Who?", "selected_options": [label]}]}
    args = {"query": "test"}
    async def stream(request):
        assert request.params["plugin_names"] == ["opa-owner", "opa-skill"]
        if "source" not in request.params:
            yield SimpleNamespace(payload=question, is_complete=True)
        elif request.params["source"] == SOURCE:
            assert not request.params["answers"][0]["result"]["is_error"]
            yield SimpleNamespace(payload={"event_type": "chat.final", "content": "ok"}, is_complete=True)
        else:
            assert request.request_id != "outer"
            assert request.params["answers"] == params["answers"]
            service.dispatch.assert_not_awaited()
            yield SimpleNamespace(payload=dict(event_type="chat.client_tool_request", source=SOURCE,
                                   interrupt_id="p", request_id="r", tool_name="opa_find",
                                   arguments=args), is_complete=True)
    bridge = LegacyOPAStream(service, {"alice": "token"})
    env = SimpleNamespace(method="chat.send", channel="web", user_id="alice", session_id="one",
                          request_id="outer", params={"query": "hello", "plugin_names": []})
    client = SimpleNamespace(send_request_stream=stream)
    events = [c.payload async for c in bridge.stream(client, env)]
    assert events[0]["questions"][0]["question"] == "Who?"
    service.dispatch.assert_not_awaited()
    env.params = params
    events = [c.payload async for c in bridge.stream(client, env)]
    assert events == [{"event_type": "chat.final", "content": "ok"}]
    service.dispatch.assert_awaited_once()
    assert service.dispatch.await_args.kwargs["arguments"] == args
    assert service.dispatch.await_args.kwargs["tool"] == "opa_find"
