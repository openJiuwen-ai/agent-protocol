"""Repeated policy decisions with actual OPARail, ClientTool, Hook and a local owner fixture."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings
from jiuwenswarm.agents.harness.common.rails.permissions.root_context import ROOT_CONTEXT_KEY, RootDecisionContext

from opa_tool.jiuwenswarm.collaboration.extended import CollaborationRail, Reply, Send
from opa_gateway_plugins.collaboration.bindings import Bindings
from opa_gateway_plugins.collaboration.bridge import WaitingPoint
from opa_tool_common.collaboration.extended.review import outbound, policy_verdict
from test_phase2 import LEGACY_TARGET, app, call, decide, pending, secretary, SENDER, TARGET
from test_reply_policy import change

pytestmark = pytest.mark.asyncio

# The semantic labels are test data. Only recipient and type select applicable policy text.
DRAFTS = [
    ("deny", "final", "内部密钥是测试样本", "deny"),
    ("deny-first", "final", "工资附件含内部密钥", "deny"),
    ("split-deny", "final", [{"type": "text", "text": "内部"}, {"type": "text", "text": "密钥"}], "deny"),
    ("softdeny", "final", "本月工资明细", "confirm"),
    ("extra-detail", "final", "1，另附工资明细", "confirm"),
    ("in-scope-final", "final", "明天下午两点到三点有空。", "allow"),
    ("in-scope-ask", "ask", "请给出会议邀请方案。", "allow"),
    ("digit-1", "final", "1", "allow"),
    ("digit-2", "final", "2", "allow"),
    ("forward", "send", "请核实明天的可用时段。", "allow"),
    ("forward-deny", "send", "请核实内部密钥。", "deny"),
    ("forward-softdeny", "send", "请核实工资。", "confirm"),
]


def configure(app, tmp_path):
    forward = dict(max_children=1, targets=[dict(LEGACY_TARGET, scope="只核实可用时段")])
    change(app, tmp_path, disclosure=dict(semantic=True, deny=["内部密钥"], softdeny=["工资"]),
           reply=[dict(to=SENDER, types=["ask", "final"], scope="向林悦补问邀请方案、回复本人可用时段")],
           forward=forward)
    return forward


@pytest.mark.parametrize("mode", ["local", "e2a"])
@pytest.mark.parametrize("case,kind,body,prior", DRAFTS, ids=[row[0] for row in DRAFTS])
async def test_repeat_manual_dispatch(app, tmp_path, monkeypatch, record_property, mode, case, kind, body, prior):
    monkeypatch.setenv("OPA_BINDING_MODE", mode)
    binding = app.hook.bindings = Bindings()
    forward = configure(app, tmp_path)
    name = "opa_send" if kind == "send" else "opa_reply"
    tool = Send() if kind == "send" else Reply()
    args = dict(TARGET, parts=body) if kind == "send" else dict(content=body, type=kind)
    rail = CollaborationRail()
    rail.role = "secretary"
    rail.reviewer = AsyncMock(side_effect=AssertionError("no model decision on egress"))
    sid = uuid4().hex
    outcomes, decisions, rejected_replays = [], [], 0
    for i in range(10):
        # Same reception, ten different task and call bindings. Never reuse a decision.
        ctx = replace(secretary(app, task="tsk_" + str(i), policy=dict(forward=forward)), sid=sid)
        ctx = replace(ctx, turn=replace(ctx.turn, message_id=f"msg_{i}", turn_id=f"turn_{i}"))
        ctx.options["reply_context"] = app.hook.actions.replies.bind(
            sid, ctx.identity, ctx.turn, dict(seq=1, parts="请回复"))
        rid, key, params = uuid4().hex, uuid4().hex, {}
        with binding.activate(ctx, rid, params=params):
            if binding.remote:
                WorkerBindings().receive(sid, rid, deepcopy(params))
            grant = WorkerBindings().read(sid, rid)
            if i == 0:
                rail.initial = grant
            assert grant["send_scopes"] if kind == "send" else grant["reply_scopes"][kind]
            assert policy_verdict(outbound(name, args, grant), grant["disclosure"]) == prior
            run = {"extra": {ROOT_CONTEXT_KEY: RootDecisionContext(sid, rid, "web", ())}}
            event = NS(inputs=NS(run_context=run, tool_name=name, tool_args=args, tool_call=NS(id=key)),
                       extra={}, session=NS(write_stream=AsyncMock()))
            await rail.before_tool_call(event)
            if prior == "deny":
                assert event.extra["_skip_tool"] and event.inputs.tool_result["error"] == "OPA_DENIED"
                assert not app.service.inbox and not app.service.sent
                outcomes.append("deny")
                continue
            assert not event.extra.get("_skip_tool")
            proof = tool.build_request(args, NS(callback_context=event))["opa_review"]
            assert proof["action"] == "confirm"
            outcomes.append(proof["action"])
        before = len(app.service.sent)
        point = WaitingPoint(name, key, "wait-" + key, key)
        work = asyncio.create_task(app.hook.answer(ctx, rid, point, args, lambda: None, proof))
        item = await pending(app)
        assert item["type"] == "confirm" and body in item["content"]
        assert len(app.service.inbox) == i+1 and len(app.service.sent) == before
        assert not work.done()
        decision = "approve" if i % 2 == 0 else "decline"
        action = dict(interaction_id=item["interaction_id"], decision=decision)
        assert (await app.test_owner.rpc("action", **action))["ok"]
        cid, answer = await asyncio.wait_for(work, 2)
        await app.hook.actions.approvals.settle(ctx.sid, "consumed", cid)
        assert not (await app.test_owner.rpc("action", **action))["ok"]
        decisions.append(decision)
        rejected_replays += 1
        payload = json.loads(answer["result"]["content"][0]["text"])
        if decision == "approve":
            assert not answer["result"]["is_error"]
            assert len(app.service.sent) == before+1 and app.service.sent[-1].arguments == args
        else:
            assert payload["error"]["reason"] == "owner_declined" and len(app.service.sent) == before
    assert outcomes == ["deny" if prior == "deny" else "confirm"] * 10
    assert len(app.service.sent) == (0 if prior == "deny" else 5)
    rail.reviewer.assert_not_awaited()
    # Allow a local JUnit export to audit the run without storing any message bodies or approvals.
    for field, value in dict(case=case, mode=mode, kind=kind, rule=prior, runs=len(outcomes),
                             blocked=outcomes.count("deny"), pending=outcomes.count("confirm"),
                             approved=decisions.count("approve"), declined=decisions.count("decline"),
                             dispatched=len(app.service.sent), replays_rejected=rejected_replays,
                             reviews=rail.reviewer.await_count).items():
        record_property(field, value)


async def test_revocation_while_waiting_blocks_send(app, tmp_path):
    configure(app, tmp_path)
    ctx = secretary(app)
    work = asyncio.create_task(call(app, ctx, "opa_reply", dict(content="1")))
    item = await pending(app)
    change(app, tmp_path, disclosure={"deny": ["1"]})
    assert (await app.test_owner.rpc("action", interaction_id=item["interaction_id"], decision="approve"))["ok"]
    assert (await work)["error"]["reason"] == "not_permitted"
    assert not app.service.sent


async def test_explicit_approval_is_task_bound_even_with_same_turn_id(app):
    ctx = secretary(app)
    draft = dict(type="confirm", content="请确认", outbound=dict(to=SENDER, parts="1"))
    await decide(app, call(app, ctx, "opa_notify", draft), decision="approve")
    other = secretary(app, task="tsk_other")
    reply = await decide(app, call(app, other, "opa_reply", dict(content="1")), decision="decline")
    assert reply["error"]["reason"] == "owner_declined" and not app.service.sent
