"""Native Web history must survive deletion of the agent's execution session."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from .host import REQUIRES_LEGACY_CHANNELS

from opa_gateway_plugins.native_gateway.secretary_view import PREFIX
from opa_service.state_store import OPAStateStore
from opa_gateway_plugins.native_gateway.web_secretary import PROJECT, WebSecretaryView


@pytest.fixture
def web(tmp_path):
    path = tmp_path / "history.db"

    def reopen():
        return OPAStateStore(path, encrypt=json.dumps, decrypt=json.loads, audit_key=b"test")

    store = reopen()
    store.save_task("bob", "t1", "receiver", "completed", {
        "requester": "alice", "secretary_session": "ag-ui-private",
    })
    store.save_task("alice", "t1", "requester", "completed", {"target": "bob"})
    for i, (kind, text) in enumerate([
        ("request", "会议邀请\n{\"kind\":\"meeting_invitation\",\"secret\":\"private\"}"),
        ("update", "同意参会"),
        ("request", "OPA-Commit private\n请同步\n{\"kind\":\"sync\",\"source_ref\":\"private\"}"),
        ("close", "已写入个人日历\n{\"kind\":\"receipt\",\"stored\":true}"),
    ]):
        store.reserve_message("bob", "out" if i % 2 else "in", {
            "id": str(i), "task": "t1", "kind": kind, "from": {"owner": "bob" if i % 2 else "alice"},
            "parts": [{"type": "text", "text": text}], "created_at": "2026-12-15T07:00:00+00:00",
        })
    messaging = SimpleNamespace(identities={"tui": "bob", "uid": "bob", "other": "alice"},
                                local_accounts=["alice", "bob"])
    view = WebSecretaryView(reopen(), messaging, {"uid": "bob", "other": "alice"})
    return view, SimpleNamespace(verified_user_id="uid"), SimpleNamespace(
        send_event=AsyncMock(), send_response=AsyncMock())


@pytest.mark.asyncio
async def test_native_sidebar_and_readonly_metadata(web):
    view, peer, channel = web
    data = {"projects": [{"project_id": "default"}]}
    await view.extend_list(peer, "project.list", {}, data)
    assert [row["project_id"] for row in data["projects"]] == ["default", PROJECT]
    assert await view.handle(channel, peer, "r", "project.get_sessions", {"project_id": PROJECT}, "")
    row, = channel.send_response.await_args.kwargs["payload"]["sessions"]
    assert row["session_id"] == PREFIX + "t1" and row["npc_session"] and row["read_only"]
    assert "alice" in row["title"] and "private" not in str(row)
    assert await view.handle(channel, peer, "r", "session.get_metadata", {}, row["session_id"])
    assert channel.send_response.await_args.kwargs["payload"] == row
    assert not await view.handle(channel, peer, "r", "chat.send", {}, "normal")
    data = dict(sessions=[{"title": "regular"}], total=1, limit=1, offset=0)
    await view.extend_list(peer, "session.list", {}, data)
    assert data["total"] == 2 and data["sessions"] == [{"title": "regular"}]
    data = dict(sessions=[], total=1, limit=1, offset=1)
    await view.extend_list(peer, "session.list", {}, data)
    assert data["sessions"] == [row]


@pytest.mark.asyncio
async def test_cursor_history_is_newest_first_and_sanitized(web):
    view, peer, channel = web
    cursor = None
    messages = []
    for more in (True, False):
        channel.send_event.reset_mock()
        assert await view.handle(channel, peer, "r", "history.get", {"cursor": cursor, "limit": 2}, PREFIX + "t1")
        frames = [call.args[2] for call in channel.send_event.await_args_list]
        assert all(frame["cursor"] == cursor and frame["session_id"] == PREFIX + "t1" for frame in frames)
        assert frames[-1]["status"] == "done" and frames[-1]["has_more"] is more
        cursor = frames[-1]["next_cursor"]
        messages.extend(frame["message"] for frame in frames[:-1])
    assert cursor is None and "private" not in str(messages)
    assert [row["role"] for row in messages] == ["assistant", "user"] * 2
    assert len({row["id"] for row in messages}) == 4
    for row, text in zip(messages, ["已写入个人日历", "请同步", "同意参会", "会议邀请"]):
        assert text in row["content"]
    assert "alice" in messages[-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", [None, "", "tui", "other", "unknown"])
async def test_no_tui_fallback_or_cross_account_reads(web, principal):
    view, peer, channel = web
    peer.verified_user_id = principal
    data = {"projects": []}
    await view.extend_list(peer, "project.list", {}, data)
    assert data == {"projects": []}
    for method in ("history.get", "session.get_metadata"):
        assert await view.handle(channel, peer, "r", method, {"user_id": "uid"}, PREFIX + "t1")
        assert channel.send_response.await_args.kwargs["code"] == "NOT_FOUND"
    channel.send_event.assert_not_awaited()


@pytest.mark.asyncio
@REQUIRES_LEGACY_CHANNELS
async def test_web_dispatch_rejects_writes_before_agent_callback(web):
    from agent_gateway.channel_manager.web.invoke import dispatch_web_request

    view, peer, channel = web
    channel.opa_web_secretary = view
    channel._on_message_cb = AsyncMock(return_value=True)
    for method, params in [
        ("chat.send", {"session_id": PREFIX + "t1"}), ("session.delete", {"session_id": PREFIX + "t1"}),
        ("session.rename", {"session_id": PREFIX + "t1"}), ("project.remove", {"project_id": PROJECT}),
        ("session.archive", {"session_ids": [PREFIX + "t1"]}),
    ]:
        await dispatch_web_request(channel, method=method, params=params, request_id="r", outbound=peer,
                                   session_id=params.get("session_id", "generated"), user_message=SimpleNamespace(metadata={}))
        assert channel.send_response.await_args.kwargs["code"] == "FORBIDDEN"
    channel._on_message_cb.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_messages_do_not_shift_the_next_page(web):
    view, peer, channel = web
    sid = PREFIX + "t1"
    await view.handle(channel, peer, "1", "history.get", {"limit": 2}, sid)
    cursor = channel.send_event.await_args.args[2]["next_cursor"]
    view.store.reserve_message("bob", "in", {
        "id": "4", "task": "t1", "kind": "request", "from": {"owner": "alice"},
        "parts": [{"type": "text", "text": "新消息"}],
    })
    channel.send_event.reset_mock()
    await view.handle(channel, peer, "2", "history.get", {"cursor": cursor}, sid)
    page = [call.args[2]["message"]["content"] for call in channel.send_event.await_args_list[:-1]]
    assert len(page) == 2 and "同意参会" in page[0] and "会议邀请" in page[1]
    channel.send_event.reset_mock()
    for invalid in ("0:1", "-1", "bad", {}, "9:0"):
        await view.handle(channel, peer, "3", "history.get", {"cursor": invalid}, sid)
        assert channel.send_response.await_args.kwargs["code"] == "INVALID_PARAMS"
    channel.send_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_filtered_lists_and_unrelated_sessions_are_unchanged(web):
    view, peer, channel = web
    for params in ({"work_mode": "code"}, {"filter": "pinned"}, {"project_id": "default"}):
        payload = {"projects": []}
        assert await view.extend_list(peer, "project.list", params, payload) == {"projects": []}
    for method in ("history.get", "session.get_metadata", "session.delete"):
        assert not await view.handle(channel, peer, "r", method, {}, "ordinary")
    channel.send_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_store_failure_preserves_native_sidebar_and_denies_history(web, monkeypatch):
    view, peer, channel = web

    def unavailable(*args, **kwargs):
        raise ValueError("private decryption details")

    monkeypatch.setattr(view.store, "member_tasks", unavailable)
    payload = {"projects": [{"project_id": "default"}]}
    await view.extend_list(peer, "project.list", {}, payload)
    assert payload == {"projects": [{"project_id": "default"}]}
    assert await view.handle(channel, peer, "r", "history.get", {}, PREFIX + "t1")
    assert channel.send_response.await_args.kwargs["code"] == "INTERNAL_ERROR"
    assert "private" not in str(channel.send_response.await_args)
    channel.send_event.assert_not_awaited()


@pytest.mark.asyncio
@REQUIRES_LEGACY_CHANNELS
async def test_opa_ack_cannot_be_forwarded_from_web(web):
    from agent_gateway.channel_manager.web.invoke import dispatch_web_request

    _, peer, channel = web
    channel._on_message_cb = AsyncMock()
    await dispatch_web_request(channel, method="opa.call.ack", params={}, request_id="r", outbound=peer,
                               session_id="session", user_message=SimpleNamespace(metadata={}))
    assert channel.send_response.await_args.kwargs["code"] == "FORBIDDEN"
    channel._on_message_cb.assert_not_awaited()
