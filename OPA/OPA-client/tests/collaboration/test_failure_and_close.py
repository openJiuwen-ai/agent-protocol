"""Public failure results and authenticated, history-preserving lifecycle closure."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from opa_service import Context, NotDelivered

from fixture_service import LOAN
from test_core_adapter import pair, owner, send
from test_phase2 import call, decide
from opa_gateway_plugins.collaboration.bridge import WaitingPoint, envelope
from opa_gateway_plugins.collaboration.contracts import SessionEndContext
from opa_gateway_plugins.collaboration.store import Store
from opa_gateway_plugins.native_gateway.client import OwnerClient


async def reception(pair):
    a, b = pair
    b.client.hook = b.hook
    native = b.client.send_sourced_stream
    async def measured(env):
        async for item in native(env):
            item.payload.payload["usage"] = {"total_tokens": 4}
            yield item
    b.client.send_sourced_stream = measured
    result = await decide(b, call(a, owner(a), "opa_send", send()), decision="approve")
    assert result["status"] == "replied"
    async with asyncio.timeout(3):
        while b.service.host.turns:
            await asyncio.sleep(.01)
    return b.service.core.db.rows("inbox")[0]["cid"]


@pytest.mark.asyncio
async def test_definite_non_delivery_returns_failed_without_resending_new_message(pair):
    a, _ = pair
    attempts = []

    async def offline(card, message):
        attempts.append(message["id"])
        raise NotDelivered("private transport diagnostic")

    a.service.core.transport.send = offline
    result = await call(a, owner(a), "opa_send", send())
    assert result == {"status": "failed", "error": {"reason": "agent_unavailable", "retryable": False}}
    assert len(attempts) == 2 and len(set(attempts)) == 1


@pytest.mark.asyncio
async def test_missing_task_does_not_abort_sibling_results(pair):
    a, _ = pair
    events = {}
    for args in ({"task": "tsk_missing"}, {}):
        rid = uuid4().hex
        events[WaitingPoint("opa_task", rid, rid, rid)] = args
    results = await a.hook._batch(owner(a), uuid4().hex, events, lambda: None, {}, None)
    missing, listing = [json.loads(answer["result"]["content"][0]["text"]) for _, answer in results]
    assert missing == {"error": {"reason": "not_found", "retryable": False}}
    assert listing == {"tasks": []}


@pytest.mark.asyncio
async def test_web_receptions_close_and_preserve_history(pair):
    a, b = pair
    cid = await reception(pair)
    assert (await a.test_owner.rpc("receptions"))["payload"] == {"items": []}
    listed = await b.test_owner.rpc("receptions")
    row, = listed["payload"]["items"]
    assert row["conversation_id"] == cid and row["cardName"] == LOAN
    assert "session" not in row and "checkpoint" not in row
    assert not (await a.test_owner.rpc("close_local", conversation_id=cid))["ok"]
    before = len(b.client.requests)
    b.test_owner.changed.clear()
    result = await b.test_owner.rpc("close_local", conversation_id=cid)
    assert result["ok"] and result["payload"] == {"closed": True}
    assert b.test_owner.changed.is_set()
    requests = b.client.requests[before:]
    assert [r.method for r in requests] == ["chat.interrupt"]
    assert requests[0].params == {"intent": "cancel", "wait_for_stop": True}
    assert b.service.core.db.get("inbox", cid)["released"]
    assert b.store.one("SELECT state FROM sessions")[0] == "closed"
    assert b.store.one("SELECT COUNT(*) FROM turns")[0] > 0
    assert b.service.core.db.rows("in")[0]["events"]
    assert (await b.test_owner.rpc("receptions"))["payload"]["items"] == []
    assert (await b.test_owner.rpc("close_local", conversation_id=cid))["ok"]
    assert len(b.client.requests[before:]) == 1


@pytest.mark.asyncio
async def test_host_release_failure_keeps_cleanup_pending(pair):
    _, b = pair
    cid = await reception(pair)
    native = b.client.send_request
    b.client.send_request = AsyncMock(return_value=NS(ok=True, payload={"success": False}))
    assert (await b.test_owner.rpc("close_local", conversation_id=cid))["ok"]
    rel = b.service.core.db.get("inbox", cid)
    assert rel["closed"] and not rel.get("released")
    b.client.send_request = native
    await b.service.core._tick(b.service.address)
    assert b.service.core.db.get("inbox", cid)["released"]


@pytest.mark.asyncio
async def test_cleanup_uses_native_interrupt_contract(pair):
    from e2a.message import ReqMethod
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.server.handlers.chat import handle_chat_cancel

    _, b = pair
    cid = await reception(pair)
    drain = AsyncMock()
    sink = NS(send_response=AsyncMock())
    services = NS(execution_runtime=lambda: NS(stop_session_for_archive=drain))

    async def native_handler(env, **kwargs):
        # Resolve the wire method with the real SDK, then invoke the native handler.
        assert ReqMethod(env.method) == ReqMethod.CHAT_CANCEL
        request = AgentRequest(request_id=env.request_id, channel_id=env.channel,
            session_id=env.session_id, user_id=env.user_id, req_method=ReqMethod(env.method), params=env.params)
        await handle_chat_cancel(NS(request=request, services=services, sink=sink))
        return sink.send_response.call_args.args[0]

    b.client.send_request = native_handler
    assert (await b.test_owner.rpc("close_local", conversation_id=cid))["ok"]
    drain.assert_awaited_once()
    assert drain.call_args.kwargs["session_id"] == b.store.one("SELECT sid FROM sessions")[0]
    assert b.service.core.db.get("inbox", cid)["released"]


@pytest.mark.asyncio
async def test_deleted_owner_session_persists_retry_across_disconnect(pair):
    a, b = pair
    cid = await reception(pair)
    env = envelope("session.delete", a.service.username, "chat", session_id="chat")
    active = a.connection.active
    captured = a.session_end_context(env, "chat")
    a.connection.active = None
    assert not (await a.session_ended(env, "chat", principal=captured))["closed"]
    # Reopen the local journal as after a Gateway restart.
    a.store = Store(a.store.root)
    assert a.store.one("SELECT confirmed FROM ended_sessions WHERE sid='chat'")[0] == 0
    a.connection.active = active
    await a._flush_session_ends()
    assert b.service.core.db.get("inbox", cid)["closed"]
    assert a.store.one("SELECT confirmed FROM ended_sessions WHERE sid='chat'")[0] == 1
    before = len(a.service.core.transport.sent)
    await a._flush_session_ends()
    assert len(a.service.core.transport.sent) == before
    with pytest.raises(PermissionError, match="session ended"):
        await anext(a.stream(a.client, envelope("chat.send", a.service.username, "chat", query="again")))


@pytest.mark.asyncio
async def test_native_delete_calls_new_runtime_only_after_verified_success(pair):
    a, b = pair
    cid = await reception(pair)
    web = a.test_owner
    client = OwnerClient(NS(runtime=a, is_enabled=lambda: True, channel=web))
    client.raw = NS(send_request=AsyncMock(return_value=NS(ok=False)))
    env = envelope("session.delete", a.service.username, "chat", session_id="chat")
    env.channel_context = {"ws_id": web.peer._jiuwen_ws_id}
    await client.send_request(env)
    assert not b.service.core.db.get("inbox", cid)["closed"]
    client.raw.send_request.return_value.ok = True
    expected_user = web.peer.verified_user_id
    web.peer.verified_user_id = "other"
    await client.send_request(env)
    assert not b.service.core.db.get("inbox", cid)["closed"]
    web.peer.verified_user_id = expected_user
    await client.send_request(env)
    assert b.service.core.db.get("inbox", cid)["closed"]


@pytest.mark.asyncio
async def test_secretary_and_stale_connection_cannot_end_owner_session(pair):
    a, b = pair
    await reception(pair)
    sid = b.store.one("SELECT sid FROM sessions")[0]
    for ctx in (SessionEndContext(connection=b.connection.active, session_id=sid),
                SessionEndContext(connection=replace(b.connection.active, binding_ref="stale"), session_id="chat")):
        with pytest.raises(PermissionError):
            await b.service.dispatch({"type": "session_end"}, ctx)
    with pytest.raises(PermissionError):
        await b.service.core.dispatch({"type": "receptions"},
            Context("e2a", b.service.address, b.connection.active.source.connection_id, sid, "secretary"))


@pytest.mark.asyncio
async def test_delete_while_already_disconnected_uses_saved_owner(pair):
    a, _ = pair
    a.client.hook = a.hook
    a.client.attempt = ("opa_task", {})
    env = envelope("chat.send", a.service.username, "saved-owner", query="recent tasks")
    _ = [item async for item in a.stream(a.client, env)]
    active = a.connection.active
    a.connection.active = None
    deleted = envelope("session.delete", a.service.username, "saved-owner")
    assert a.session_end_context(deleted, "saved-owner") == active.principal
    assert not (await a.session_ended(deleted, "saved-owner"))["closed"]
    with pytest.raises(PermissionError):
        a.session_end_context(envelope("session.delete", "other", "saved-owner"), "saved-owner")
    a.connection.active = active
    await a._flush_session_ends()
    assert a.store.one("SELECT confirmed FROM ended_sessions WHERE sid='saved-owner'")[0] == 1
