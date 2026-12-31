"""Local regression of workspace approvals through the OPA ClientTool and Web boundaries."""
import asyncio
from dataclasses import replace
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml

from opa_gateway_plugins import workspace as ws
from opa_gateway_plugins.collaboration.bridge import WaitingPoint
from opa_gateway_plugins.collaboration.policy import Policies
from opa_gateway_plugins.workspace import actions
from opa_gateway_plugins.workspace.approval import ApprovalDenied, Issue
from opa_tool_common.collaboration.resource_call import receipt
from fixture_service import settings
from test_calendar import EXAMPLES, event
from test_phase2 import app, call, decide, pending, proof_for, secretary


REOPEN = dict(type="ask", content="meeting-1 确认已超时。需要新确认卡请回复“重新申请”。")


def reception(app, task="tsk_parent"):
    ctx = secretary(app, task=task)
    ws.attach(ctx.options, ctx.connection.principal, ctx.turn, ctx.sender)
    return ctx


@pytest.fixture
def request_data(app, event, tmp_path, monkeypatch):
    monkeypatch.setenv("OPA_WORKSPACE_HOME", str(tmp_path.resolve() / "local"))
    ctx = secretary(app)
    user = ctx.connection.principal
    root = EXAMPLES / "meeting/bob/workspace"
    ws.publish(user, root, card=ctx.turn.card_name, visitors=[ctx.sender],
               expected=ws.digest(ws.inspect_folder(root)))
    sender = ctx.sender.split("/")[0]
    event.update(organizer=sender, participants=sorted([sender, user.agent]))
    return reception(app), dict(tool_id="calendar", operation="accept", args=event)


@pytest.mark.parametrize("seconds", [0, -1, True, False, "900", 1.5, None, 3601, "legacy"])
def test_invalid_timeout_rejected_at_policy_load(tmp_path, seconds):
    file = tmp_path / "policy.yaml"
    resource = dict(workspace_timeout_seconds=seconds)
    if seconds == "legacy":
        resource = dict(calendar_accept_timeout_seconds=300)
    file.write_text(yaml.safe_dump(dict(profiles=dict(test=dict(enabled=True, resources=resource)))))
    with pytest.raises(ValueError, match="workspace_timeout_seconds"):
        Policies(settings(tmp_path, "user", "desk")["service_config"], file)


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds,remaining,window", [(None, 1800, 900), (1, 150, 1), (3600, 45, 45)])
@pytest.mark.parametrize("choice", ["approve", "decline"])
async def test_decision_clock_and_hard_task_deadline(app, request_data, monkeypatch, seconds, remaining, window, choice):
    ctx, args = request_data
    now = time.time()
    ctx = replace(ctx, deadline=now + remaining)
    if seconds is not None:
        ctx.options["resources"]["workspace_timeout_seconds"] = seconds
    monkeypatch.setattr(actions, "time", NS(time=lambda: now))
    res = app.hook.actions.resources
    job = asyncio.create_task(call(app, ctx, "workspace_tool", args))
    card = await pending(app)
    assert card["type"] == "resource" and card["expires_at"] == now + window
    key = card["interaction_id"]
    now = card["expires_at"] - .01
    res.decide(ctx.connection, dict(interaction_id=key, decision=choice))
    now += .02  # Only the waiting coroutine is late.
    result = await asyncio.wait_for(job, 2)
    if window == remaining:
        assert "error" in result and res.receipts[key][1] == "failed"
        with ws.database() as db:
            assert db.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0
    else:
        assert result["approved"] == (choice == "approve")
        assert res.receipts[key][1] == ("consumed" if choice == "approve" else "rejected")
    assert not res.pending and not app.service.sent


async def expire(app, ctx, args, monkeypatch, *, deadline=False):
    """Advance only the local card's clock, leaving the Web and Service clocks intact."""
    now = time.time()
    if deadline:
        ctx = replace(ctx, deadline=now + 30)
    res = app.hook.actions.resources
    shown = []

    async def advance(principal):
        nonlocal now
        if res.pending:
            card, = res.snapshot(ctx.connection)
            shown.append(card["interaction_id"])
            now = card["expires_at"]
            with pytest.raises(PermissionError):
                res.decide(ctx.connection, dict(interaction_id=shown[0], decision="approve"))

    with monkeypatch.context() as patch:
        patch.setitem(ctx.options["resources"], "workspace_timeout_seconds", 90 if deadline else 1)
        patch.setattr(actions, "time", NS(time=lambda: now))
        patch.setattr(res, "notify", advance)
        result = await asyncio.wait_for(call(app, ctx, "workspace_tool", args), 2)
    assert result == dict(approved=False, status="timed_out", may_request_once=not deadline)
    assert len(shown) == 1 and not res.pending
    assert not (await app.test_owner.rpc("action", interaction_id=shown[0], decision="approve"))["ok"]
    assert not app.service.sent


@pytest.mark.asyncio
async def test_real_wait_removes_card_and_allows_only_one_reopen(app, request_data):
    ctx, args = request_data
    ctx.options["resources"]["workspace_timeout_seconds"] = 1
    for attempt in range(2):
        job = asyncio.create_task(call(app, ctx, "workspace_tool", args))
        assert (await pending(app))["type"] == "resource"
        result = await asyncio.wait_for(job, 3)
        assert result == dict(approved=False, status="timed_out", may_request_once=not attempt)
        assert (await app.test_owner.rpc("snapshot"))["payload"]["items"] == []
        assert "error" in await call(app, ctx, "workspace_tool", args)
        if not attempt:
            await decide(app, call(app, ctx, "opa_notify", REOPEN), answer="重新申请")
    assert (await call(app, ctx, "opa_notify", REOPEN))["error"]["code"] == "retry_stopped"
    assert not app.service.sent


@pytest.mark.asyncio
async def test_timeout_at_task_deadline_never_offers_reopen(app, request_data, monkeypatch):
    await expire(app, *request_data, monkeypatch, deadline=True)
    assert not app.hook.actions.resources.retries


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["认可", "同意参会", "不要重新申请", "不参加"])
async def test_only_a_new_exact_answer_can_reopen(app, request_data, monkeypatch, answer):
    ctx, args = request_data
    await decide(app, call(app, ctx, "opa_notify", REOPEN), answer="重新申请")
    await expire(app, ctx, args, monkeypatch)
    assert "error" in await call(app, ctx, "workspace_tool", args)
    await decide(app, call(app, ctx, "opa_notify", REOPEN), answer=answer)
    for name, values in (("workspace_tool", args), ("opa_notify", REOPEN)):
        assert (await call(app, ctx, name, values))["error"]["code"] == "retry_stopped"
    assert not app.hook.actions.resources.pending and not app.service.sent


@pytest.mark.asyncio
async def test_reopen_bound_to_original_question_turn_task_and_proposal(app, request_data, monkeypatch):
    ctx, args = request_data
    await expire(app, ctx, args, monkeypatch)
    wrong = dict(REOPEN, content=REOPEN["content"].replace("meeting-1", "meeting-10"))
    assert "error" in await call(app, ctx, "opa_notify", wrong)
    later = replace(ctx, turn=replace(ctx.turn, turn_id="turn2"))
    evidence = app.hook.actions.replies.bind(ctx.sid, ctx.identity, later.turn, dict(seq=1, parts="续答"))
    later = replace(later, options=dict(ctx.options, reply_context=evidence))
    assert "error" in await call(app, later, "opa_notify", REOPEN)
    ordinary = dict(type="ask", content="是否需要补充信息？")
    await decide(app, call(app, ctx, "opa_notify", ordinary), answer="重新申请")
    await decide(app, call(app, reception(app, "tsk_other"), "opa_notify", REOPEN), answer="重新申请")
    assert "error" in await call(app, ctx, "workspace_tool", args)
    await decide(app, call(app, ctx, "opa_notify", REOPEN), answer="重新申请")
    assert "error" in await call(app, later, "workspace_tool", args)
    for changes in (dict(id="meeting-2"), dict(title="changed")):
        altered = dict(args, args=dict(args["args"], **changes))
        assert "error" in await call(app, ctx, "workspace_tool", altered)
    assert "error" in await call(app, ctx, "opa_notify", REOPEN)
    approved = await decide(app, call(app, ctx, "workspace_tool", args), decision="approve")
    assert approved == dict(approved=True, consent=receipt("calendar", args["args"], ctx.turn.task))
    assert await call(app, ctx, "workspace_tool", args) == approved
    assert not app.hook.actions.resources.pending and not app.service.sent


@pytest.mark.asyncio
async def test_recheck_conflict_spends_retry(app, request_data, monkeypatch):
    ctx, args = request_data
    await expire(app, ctx, args, monkeypatch)
    await decide(app, call(app, ctx, "opa_notify", REOPEN), answer="重新申请")
    with monkeypatch.context() as patch:
        patch.setattr(actions, "run", lambda *_: {"result": {"available": False}})
        assert await call(app, ctx, "workspace_tool", args) == {"available": False}
    assert (await call(app, ctx, "workspace_tool", args))["error"]["code"] == "retry_stopped"
    assert not app.hook.actions.resources.pending


@pytest.mark.asyncio
async def test_decline_on_new_card_is_final(app, request_data, monkeypatch):
    ctx, args = request_data
    await expire(app, ctx, args, monkeypatch)
    await decide(app, call(app, ctx, "opa_notify", REOPEN), answer="重新申请")
    denied = await decide(app, call(app, ctx, "workspace_tool", args), decision="decline")
    assert denied == {"approved": False}
    assert await call(app, ctx, "workspace_tool", args) == denied
    assert (await call(app, ctx, "opa_notify", REOPEN))["error"]["code"] == "retry_stopped"
    assert not app.hook.actions.resources.pending and not app.service.sent


@pytest.mark.asyncio
async def test_unanswered_question_consumes_one_chance(app, request_data, monkeypatch):
    ctx, args = request_data
    await expire(app, ctx, args, monkeypatch)
    ask = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(app.hook.actions.approvals, "ask", ask)
    for _ in range(2):
        assert "error" in await call(app, ctx, "opa_notify", REOPEN)
    ask.assert_awaited_once()
    assert "error" in await call(app, ctx, "workspace_tool", args)


@pytest.mark.asyncio
async def test_notification_failure_and_cancellation_are_not_approval_timeouts(app, request_data, monkeypatch):
    ctx, args = request_data
    res = app.hook.actions.resources
    with monkeypatch.context() as patch:
        patch.setattr(res, "notify", AsyncMock(side_effect=TimeoutError("private diagnostics")))
        result = await call(app, ctx, "workspace_tool", args)
        assert result == {"error": dict(reason="not_permitted", retryable=False)}
    job = asyncio.create_task(call(app, ctx, "workspace_tool", args))
    await pending(app)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert not res.pending and not res.retries and not app.service.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,code", [
    (None, "missing_authorization"),
    ("decline", "approval_declined"),
    ("approve", "receipt_mismatch"),
])
async def test_invalid_receipt_feedback_stays_local(app, request_data, choice, code):
    from openjiuwen.core.foundation.tool.client import ClientToolResult
    from opa_tool.jiuwenswarm.collaboration.extended import Reply

    ctx, args = request_data
    old = receipt("calendar", args["args"], "tsk_other")
    current = receipt("calendar", args["args"], ctx.turn.task)
    if choice:
        answer = await decide(app, call(app, ctx, "workspace_tool", args), decision=choice)
        if choice == "decline":
            assert answer == {"approved": False}
            assert await call(app, ctx, "workspace_tool", args) == answer
            assert (await call(app, ctx, "opa_notify", REOPEN))["error"]["code"] == "retry_stopped"
            other = dict(args, args=dict(args["args"], id="changed"))
            assert "error" in await call(app, ctx, "workspace_tool", other)
        else:
            assert answer["consent"] == current
    draft = dict(type="ask", content=f"回执 {old}，请补充信息。")
    rid = uuid4().hex
    point = WaitingPoint("opa_reply", rid, rid, rid)
    proof = await proof_for(app, ctx, point.name, draft, rid, "confirm")
    _, answer = await app.hook.answer(ctx, rid, point, draft, lambda: None, proof)
    output = await Reply().complete(draft, ClientToolResult(**answer["result"]), NS())
    error = json.loads(output.data["content"])["error"]
    assert not output.success
    assert error == dict(reason="not_permitted", retryable=False, code=code, detail=Issue[code.upper()].value)
    assert old not in str(output) and current not in str(output)
    assert not app.service.inbox and not app.service.sent and not app.hook.actions.resources.pending


@pytest.mark.asyncio
async def test_only_fixed_local_details_can_cross_the_bridge(app, monkeypatch):
    ctx = secretary(app)
    private = "private diagnostics"
    known = ApprovalDenied(Issue.MISSING_AUTHORIZATION)
    known.args = (private,)
    known.detail = private
    for exc in (known, ApprovalDenied(private), PermissionError(private), OSError(private)):
        monkeypatch.setattr(app.hook.actions, "execute", AsyncMock(side_effect=exc))
        payload = await call(app, ctx, "opa_reply", dict(content="确认结果"))
        expected = dict(reason="not_permitted", retryable=False)
        if exc is known:
            expected.update(code="missing_authorization", detail=Issue.MISSING_AUTHORIZATION.value)
        assert payload == {"error": expected}
    assert not app.service.inbox and not app.service.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "expire", "republish", "unreadable"])
async def test_valid_receipt_requires_separate_outbound_approval_and_live_decision(app, request_data, change):
    ctx, args = request_data
    granted = await decide(app, call(app, ctx, "workspace_tool", args), decision="approve")
    draft = dict(type="ask", content=f"同意，回执 {granted['consent']}。请发后续安排。")
    # Reusing the same session and options must not transfer a decision to another task.
    other = replace(ctx, turn=replace(ctx.turn, task="tsk_other"))
    with pytest.raises(ApprovalDenied) as blocked:
        app.hook.actions.resources.validate_reply(other, draft["content"])
    assert blocked.value.issue is Issue.MISSING_AUTHORIZATION
    other = reception(app, "tsk_other")
    assert (await call(app, other, "opa_reply", draft))["error"]["code"] == "missing_authorization"
    job = asyncio.create_task(call(app, ctx, "opa_reply", draft))
    item = await pending(app)
    assert not app.service.sent and item["type"] == "confirm"
    if change == "expire":
        with ws.database(True) as db:
            db.execute("UPDATE decisions SET expires=0")
    elif change == "unreadable":
        with ws.database(True) as db:
            db.execute("UPDATE decisions SET body='broken record'")
    elif change == "republish":
        root = EXAMPLES / "meeting/bob/workspace"
        ws.publish(ctx.connection.principal, root, card=ctx.turn.card_name, visitors=[ctx.sender],
                   expected=ws.digest(ws.inspect_folder(root)))
    assert (await app.test_owner.rpc("action", interaction_id=item["interaction_id"], decision="approve"))["ok"]
    result = await asyncio.wait_for(job, 2)
    if change == "none":
        assert result == dict(receipt="accepted", task_state="input_required")
        assert [req.arguments for req in app.service.sent] == [draft]
    elif change == "unreadable":
        assert result == {"error": dict(reason="not_permitted", retryable=False)}
        assert not app.service.sent
    else:
        assert result["error"]["code"] == ("authorization_expired" if change == "expire" else "missing_authorization")
        assert not app.service.sent
