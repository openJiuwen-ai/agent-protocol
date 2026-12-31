"""Approval protocol tests. The model comparison runs separately, without scripted tools."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings

from opa_gateway_plugins.collaboration.bindings import Bindings
from opa_gateway_plugins.collaboration.bridge import NativeResume, WaitingPoint, envelope
from opa_tool_common.collaboration.extended.review import review_fingerprint
from test_phase2 import SENDER, app, call, decide, pending, permission_event, proof_for, secretary


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["local", "e2a"])
@pytest.mark.parametrize("count", [1, 2, 3])
async def test_native_recovery_with_revised_reply(app, monkeypatch, mode, count):
    from jiuwenswarm.agents.harness.common.rails.permissions.root_context import ROOT_CONTEXT_KEY, RootDecisionContext
    from opa_tool.jiuwenswarm.collaboration.extended import CollaborationRail

    monkeypatch.setenv("OPA_BINDING_MODE", mode)
    binding = app.hook.bindings = Bindings()
    ctx = replace(secretary(app), sid=uuid4().hex)
    request = envelope("chat.send", "hdsunlan", ctx.sid, query="核实公开许可")
    root = request.request_id
    run = {"extra": {ROOT_CONTEXT_KEY: RootDecisionContext(ctx.sid, root, "web", ())}}
    rail = CollaborationRail()
    rail.role = "secretary"
    from opa_tool.jiuwenswarm.collaboration.native_reviewer import SessionReviewer
    rail.reviewer = SessionReviewer(NS(find_rail_by_name=lambda name: None,
                                       find_rails_by_type=lambda types: []))
    seen = []
    note = "请缩小披露范围"
    drafts = ["内部评审通过，尚未公开", "尚未公开", "暂无公开信息"]

    async def stream(env):
        rid = env.request_id
        source = NS(target=app.client.target, session_id=ctx.sid, request_id=rid)

        def emit(event_type, **fields):
            return NS(source=source, payload=NS(request_id=rid, is_complete=False,
                                               payload=dict(event_type=event_type, **fields)))

        if binding.remote:
            WorkerBindings().receive(ctx.sid, rid, deepcopy(env.params))
        n = len(seen)
        assert rid not in seen
        if env.params.get("source") == "client_tool_interrupt":
            # The native chain ended. A normal tool continuation has its own root.
            assert n == count + 1
            assert not env.params["answers"][0]["result"]["is_error"]
            assert "resumed_from" not in WorkerBindings().read(ctx.sid, rid)
            with pytest.raises(PermissionError):
                WorkerBindings().read(ctx.sid, root)
            yield emit("chat.tool_result", tool_name="opa_reply", tool_call_id=f"call{count}")
            yield emit("chat.final")
            return
        if n == 0:
            rail.initial = WorkerBindings().read(ctx.sid, root)
        else:
            # JiuwenSwarm restores the first root even after the second native answer.
            assert env.params["source"] == "permission_interrupt"
            assert env.params["interrupt_id"] == f"i_call{n}"
            assert env.params["request_id"] == f"call{n}"
            assert env.params["answers"] == [dict(card_id=f"call{n}",
                selected_options=["allow_once" if n == count else "reject"],
                custom_input="" if n == count else note)]
        seen.append(rid)
        for previous in seen[1:-1]:
            with pytest.raises(PermissionError):
                WorkerBindings().read(ctx.sid, previous)
        # On resume the rail runs again with the approved (or rejected) call's exact arguments.
        for index in range(max(1, n), min(n + 1, count) + 1):
            key = f"call{index}"
            args = dict(type="final", content=drafts[index - 1])
            updates = []

            async def write_stream(event):
                updates.append(event)

            event = NS(inputs=NS(run_context=run, tool_name="opa_reply", tool_args=args,
                                 tool_call=NS(id=key)), extra={}, session=NS(write_stream=write_stream))
            await rail.before_tool_call(event)
            assert not event.extra.get("_skip_tool"), event.inputs.tool_result
            grant = WorkerBindings().read(ctx.sid, root)
            assert grant["rid"] == rid and grant["task"] == ctx.turn.task
            assert event.extra["opa_review"]["fingerprint"] == review_fingerprint(
                rid, ctx.identity, "opa_reply", args, grant, key)
            for update in updates:
                yield emit("chat.tool_update", **update.payload["tool_update"])
            if n == count:
                proof = event.extra["opa_review"]
                proof["tag"] = binding.review_tag(ctx.sid, proof["fingerprint"], proof["action"])
                yield emit("chat.client_tool_request", tool_name="opa_reply", tool_call_id=key,
                           request_id=key, interrupt_id="tool-interrupt", source="client_tool_interrupt",
                           arguments=args, client_tool={"opa_review": proof})
            elif index == n:
                yield emit("chat.tool_result", tool_name="opa_reply", tool_call_id=key, is_error=True)
            else:
                yield emit("chat.ask_user_question", **permission_event(key, args))
        yield emit("chat.final")

    app.client.send_sourced_stream = stream

    async def consume():
        return [chunk async for chunk in app.hook.stream(ctx, request, lambda: None)]

    async with asyncio.TaskGroup() as group:
        group.create_task(consume())
        for i in range(count):
            item = await pending(app)
            assert item["type"] == "permission"
            choice = dict(decision="approve") if i == count - 1 else dict(decision="decline", note=note)
            result = await app.test_owner.rpc("action", interaction_id=item["interaction_id"], **choice)
            assert result["ok"]
        # Native approval does not authorize external disclosure.
        item = await pending(app)
        assert item["type"] == "confirm" and not app.service.sent
        result = await app.test_owner.rpc("action", interaction_id=item["interaction_id"], decision="approve")
        assert result["ok"]
    assert len(seen) == count + 1 and not app.hook.actions.approvals.pending
    assert [req.arguments for req in app.service.sent] == [dict(type="final", content=drafts[count - 1])]
    later = replace(ctx, turn=replace(ctx.turn, task="tsk_later", turn_id="turn2"))
    rid, params = uuid4().hex, {"query": "another task"}
    with binding.activate(later, rid, params=params):
        if binding.remote:
            WorkerBindings().receive(ctx.sid, rid, deepcopy(params))
        assert WorkerBindings().read(ctx.sid, rid)["task"] == "tsk_later"
        for old in seen:
            with pytest.raises(PermissionError):
                WorkerBindings().read(ctx.sid, old)


@pytest.mark.parametrize("change", ["rejected", "arguments", "call_id", "tool"])
def test_native_root_does_not_authorize_other_calls(change):
    args = dict(type="final", content="新版")
    card = NativeResume("opa_reply", "receipt", "second", "root", args, change != "rejected")
    event = dict(event_type="chat.client_tool_request", tool_name="opa_reply",
                 tool_call_id="second", arguments=args)
    if change == "arguments":
        event["arguments"] = dict(type="final", content="旧版")
    elif change == "call_id":
        event["tool_call_id"] = "first"
    elif change == "tool":
        event["tool_name"] = "opa_notify"
    with pytest.raises(PermissionError):
        card.match(event)


@pytest.mark.asyncio
@pytest.mark.parametrize("note", ["", "仅回复公开状态，不要转发我的备注"])
async def test_implicit_decline_is_private_non_retryable_feedback(app, note):
    from openjiuwen.core.foundation.tool.client import ClientToolResult
    from opa_tool.jiuwenswarm.collaboration.extended import Reply

    ctx, rid = secretary(app), uuid4().hex
    point = WaitingPoint("opa_reply", rid, rid, rid)
    args = dict(type="final", content="待核实")
    proof = await proof_for(app, ctx, point.name, args, rid, "confirm")
    cid, answer = await decide(app, app.hook.answer(ctx, rid, point, args, lambda: None, proof),
                               decision="decline", note=note)
    assert answer["result"]["is_error"] and not app.service.sent
    payload = json.loads(answer["result"]["content"][0]["text"])
    expected = {"error": {"reason": "owner_declined", "retryable": False}}
    if note:
        expected["note"] = note
    assert payload == expected
    # The host surfaces the failed call to the model, including its private feedback.
    output = await Reply().complete(args, ClientToolResult(**answer["result"]), NS())
    assert not output.success and json.loads(output.data["content"]) == expected
    await app.hook.actions.approvals.settle(ctx.sid, "consumed", cid)
    revised = dict(type="final", content="尚未公开")
    response = await decide(app, call(app, ctx, "opa_reply", revised, verdict="allow"), decision="approve")
    assert response["receipt"] == "accepted"
    assert [req.arguments for req in app.service.sent] == [revised]


@pytest.mark.asyncio
async def test_explicit_decline_is_a_decision_not_a_grant(app):
    ctx = secretary(app)
    args = dict(type="confirm", content="可否披露？", outbound=dict(to=SENDER, parts="待确认"))
    result = await decide(app, call(app, ctx, "opa_notify", args), decision="decline", note="请勿外发")
    assert result["approved"] is False and result["note"] == "请勿外发"
    assert not app.hook.actions.approvals.confirmed.get(ctx.sid)
    assert not app.service.sent
    blocked = await call(app, ctx, "opa_reply", dict(content="机密"))
    assert blocked == {"error": {"reason": "not_permitted", "retryable": False}}


@pytest.mark.asyncio
async def test_malformed_owner_feedback_is_not_forwarded(app, monkeypatch):
    from fixture_service import c

    async def invalid_result(req, tc):
        assert req.tool_name == "opa_notify" and req.arguments["type"] == "confirm"
        return c.ToolResult(payload={"interaction_id": "cfm_123", "approved": False,
                                     "note": {"private": "not a string"}})

    monkeypatch.setattr(app.hook.actions.approvals, "dispatch", invalid_result)
    result = await call(app, secretary(app), "opa_reply", dict(content="待核实"), verdict="confirm")
    assert result == {"error": {"reason": "not_permitted", "retryable": False}}
    assert not app.service.sent and not app.hook.actions.approvals.pending
