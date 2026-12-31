"""Policy regression at the signed Rail → Hook → Service boundary."""
import asyncio
import json
from dataclasses import replace
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings
import yaml

from fixture_service import IDS, LOAN, c
from test_phase2 import LEGACY_TARGET, SENDER, TARGET, app, call, decide, pending, proof_for, secretary, scoped_owner
from opa_gateway_plugins.collaboration.bridge import WaitingPoint
from opa_gateway_plugins.collaboration.extended.actions import scope_for
from opa_tool.collaboration.extended.review import assess
from opa_gateway_plugins.collaboration.policy import Policies, effective_profile, reply_policy
from opa_gateway_plugins.native_gateway.runtime import OPARuntime


def change(app, tmp_path, **fields):
    data = app.policies._read()
    ref = app.policies.config["policy_refs"]["sunlan-work"][LOAN]
    data["profiles"][ref].update(fields)
    app.policies.path = tmp_path / "local-policy.yaml"
    app.policies.path.write_text(yaml.safe_dump(data))


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["周三上午可以咨询。", "星期三有可供咨询的时段。"])
async def test_same_scope_needs_owner_even_after_rewording(app, body):
    ctx = secretary(app)
    args = dict(content=body)
    seen = []

    async def inspect(payload, policy):
        seen.append((payload, policy))
        return "allow"

    rid = uuid4().hex
    with app.bindings.activate(ctx, rid):
        grant = WorkerBindings().read(ctx.sid, rid)
        result = await assess("opa_reply", args, grant, inspect, tool_call_id=rid)
    assert result["action"] == "confirm" and not seen
    assert grant["reply_scopes"]["final"] and grant["trusted_user_turns"]
    assert grant["reply_context"]["history"] == [dict(request=["请问信贷咨询时间？"])]
    answer = await decide(app, call(app, ctx, "opa_reply", args), decision="approve")
    assert answer["receipt"] == "accepted" and app.service.sent[-1].arguments == args
    assert len(app.service.inbox) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    dict(reply=[]), dict(reply=[dict(to="other", scope="说明时间")]),
    dict(reply=[dict(to=SENDER, card=LOAN, scope="说明时间")]),
    dict(reply=[dict(types=["ask"], scope="只准补问")]),
    dict(disclosure=dict(semantic=False)),
])
async def test_no_implicit_authority_from_guide_or_review(app, tmp_path, fields):
    change(app, tmp_path, **fields)
    ctx = secretary(app)
    reply = await decide(app, call(app, ctx, "opa_reply", dict(content="周三。")), decision="decline")
    assert reply["error"]["reason"] == "owner_declined" and not app.service.sent


@pytest.mark.asyncio
async def test_owner_sees_only_same_task_request_and_verified_question(app, tmp_path):
    change(app, tmp_path, reply=[dict(to=SENDER, scope="答复或补问信贷咨询时间")])
    ctx = secretary(app)
    recorder = app.hook.actions.replies
    question = dict(type="ask", content="上午还是下午？", missing=[dict(path="time", required=True)])
    assert (await decide(app, call(app, ctx, "opa_reply", question), decision="approve"))["task_state"] == "input_required"
    assert len(app.service.inbox) == 1
    turn = replace(ctx.turn, turn_id="next", message_id="msg_b")
    message = dict(seq=2, parts="只考虑下午。")
    for sid, principal, ref in [(ctx.sid, ctx.identity, replace(turn, task="tsk_other")),
                                (ctx.sid, "other", turn), ("sid2", ctx.identity, turn)]:
        info = recorder.bind(sid, principal, ref, message)
        assert not info["complete"] and info["history"] == [dict(request=[message["parts"]])]
    evidence = recorder.bind(ctx.sid, ctx.identity, turn, message)
    assert evidence["complete"]
    resumed = replace(ctx, turn=turn, options=dict(ctx.options, reply_context=evidence))
    work = asyncio.create_task(call(app, resumed, "opa_reply", dict(content="周三下午。"), verdict="confirm"))
    item = await pending(app)
    assert all(text in item["content"] for text in ("请问信贷咨询时间？", "上午还是下午？", "只考虑下午。",
                                                       "周三下午。", LOAN, SENDER, turn.task))
    assert "trusted_user_turns" not in item["content"]
    await app.test_owner.rpc("action", interaction_id=item["interaction_id"], decision="decline")
    assert (await work)["error"]["reason"] == "owner_declined"
    recorder.close(ctx.sid)
    assert not recorder.bind(ctx.sid, ctx.identity, turn, message)["complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [dict(seq=1, parts="文"*6000), dict(seq=4, parts="可用时间？"),
                                      dict(seq=1, parts=[dict(type="data", schema="x", data={})])])
async def test_missing_or_oversized_evidence_cannot_auto_approve(app, message):
    ctx = secretary(app)
    info = app.hook.actions.replies.bind(ctx.sid, ctx.identity, ctx.turn, message)
    assert not info["complete"]
    ctx.options["reply_context"] = info
    res = await decide(app, call(app, ctx, "opa_reply", dict(content="周三。")), decision="decline")
    assert res["error"]["reason"] == "owner_declined" and not app.service.sent


@pytest.mark.asyncio
async def test_policy_withdrawal_never_downgrades_to_confirmation(app, tmp_path):
    ctx = secretary(app)
    change(app, tmp_path, reply=[])
    for verdict in ("allow", "confirm"):
        res = await asyncio.wait_for(call(app, ctx, "opa_reply", dict(content="周三。"), verdict=verdict), 1)
        assert res["error"]["reason"] == "not_permitted"
    assert not app.service.inbox and not app.service.sent


@pytest.mark.asyncio
async def test_hard_limits_and_no_confirm_survive_profile_override(app, tmp_path):
    change(app, tmp_path, disclosure=dict(allow_confirm=False, deny=[], softdeny=[]))
    ctx = secretary(app)
    for body, verdict in [("机密", "allow"), ("工资", "allow"), ("周三。", "timeout")]:
        res = await call(app, ctx, "opa_reply", dict(content=body), verdict=verdict)
        assert res["error"]["reason"] == "not_permitted"
    assert not app.service.inbox and not app.service.sent


@pytest.mark.asyncio
async def test_explicit_owner_forwarding_scope_is_separate(app, tmp_path, monkeypatch):
    ctx, args = scoped_owner(app, tmp_path)
    data = app.policies._read()
    data["send"][0]["allow_forward"] = True
    app.policies.path.write_text(yaml.safe_dump(data))
    ctx = replace(ctx, options=scope_for(data, owner_agent=ctx.connection.principal.agent))
    sent = []

    async def dispatch(req, tc):
        sent.append(req.arguments)
        return c.ToolResult(payload=dict(TARGET, to=args["to"], task="tsk_time",
                                         status="needs_input", question="几点？"))

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    assert "error" in await call(app, ctx, "opa_send", dict(args, allow_forward=True), proof_args=args)
    assert (await call(app, ctx, "opa_send", dict(args, allow_forward=True)))["status"] == "needs_input"
    assert sent == [dict(args, allow_forward=True)]


@pytest.mark.asyncio
async def test_forwarding_requires_matching_scope_and_parent_context(app, tmp_path, monkeypatch):
    forward = dict(max_children=1, targets=[dict(LEGACY_TARGET, scope="核对本次可用时间")])
    change(app, tmp_path, forward=forward)
    ctx = secretary(app, policy=dict(forward=forward))
    sent = []

    async def dispatch(req, tc):
        sent.append(req.arguments)
        return c.ToolResult(payload=dict(TARGET, task="tsk_time", status="needs_input", question="几点？"))

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    args = dict(TARGET, parts="请问周三方便吗？")
    assert (await decide(app, call(app, ctx, "opa_send", args), decision="approve"))["status"] == "needs_input"
    assert sent == [args] and len(app.service.inbox) == 1
    followup = app.hook.actions.limits.continuations(ctx)["tsk_time"]["followup"]["evidence"]
    assert followup["request"] == [args["parts"]]
    with pytest.raises(PermissionError, match="wrong role"):
        await call(app, secretary(app, origin="secretary", policy=dict(forward=forward)), "opa_send", args)
    assert sent == [args]


@pytest.mark.asyncio
async def test_no_legacy_runtime_or_literal_reply(app, tmp_path):
    with pytest.raises(ValueError, match="retired"):
        OPARuntime(dict(app.config, phase2=False))
    change(app, tmp_path, reply=[dict(text=["周三。"])])
    with pytest.raises(ValueError, match="migrate"):
        Policies(app.policies.config, app.policies.path)
    with pytest.raises(ValueError, match="trusted intent"):
        reply_policy(dict(trusted_user_turns=["free form"]), SENDER, None)
    upper = dict(limits=dict(max_changed_lines=8), disclosure=dict(allow_confirm=False))
    profile = dict(resources=dict(max_changed_lines=100), disclosure=dict(allow_confirm=True))
    effective = effective_profile(upper, profile)
    assert effective["resources"]["max_changed_lines"] == 8
    assert not effective["disclosure"]["allow_confirm"]


@pytest.mark.asyncio
async def test_review_cannot_be_replayed_for_different_task_even_if_content_matches(app):
    first, second = secretary(app), secretary(app, task="tsk_next")
    rid = uuid4().hex
    args = dict(content="周三。")
    proof = await proof_for(app, first, "opa_reply", args, rid, "allow")
    assert proof["action"] == "confirm"
    point = WaitingPoint("opa_reply", rid, rid, rid)
    _, answer = await app.hook.answer(second, rid, point, args, lambda: None, proof)
    result = json.loads(answer["result"]["content"][0]["text"])
    assert result["error"]["reason"] == "not_permitted"
    assert not app.service.sent and not app.service.inbox


def test_upper_intent_precedes_profile_and_cannot_be_dropped():
    upper = dict(trusted_user_turns=[dict(text="禁止披露内部明细")])
    local = dict(trusted_user_turns=[dict(text="可答复处理结果")])
    assert effective_profile(upper, local)["trusted_user_turns"] == (
        upper["trusted_user_turns"] + local["trusted_user_turns"])


def test_sender_cannot_supply_service_forwarding_context(app):
    rule = dict(LEGACY_TARGET, scope="只问可用时间")
    policy = dict(forward=dict(max_children=1, targets=[rule]))
    inbound = {"origin": "owner", "from": {"agent": SENDER}, "label": {"forward": "domain"},
               "permitted_targets": [TARGET["to"]]}
    for targets in (None, [], ["other"], {(TARGET["to"], IDS[LOAN])}):
        options = scope_for(policy, inbound, directory=app.service.directory, permitted_targets=targets)
        assert "opa_send" not in options["tools"]
        assert not options["forward_targets"] and "send_scopes" not in options
    with pytest.raises(PermissionError):
        scope_for(policy, inbound, directory=app.service.directory, permitted_targets=TARGET["to"])
    for targets in ({TARGET["to"]}, {(TARGET["to"], TARGET["profile_id"])}):
        options = scope_for(policy, inbound, directory=app.service.directory, permitted_targets=targets)
        assert "opa_send" in options["tools"]
        assert options["forward_targets"] == [TARGET]
        assert options["send_scopes"] == [dict(to=rule["to"], card=rule["cardName"], scope=rule["scope"])]


@pytest.mark.asyncio
async def test_explicit_confirmation_is_not_an_outbound_send_or_auto_grant(app):
    ctx = secretary(app)
    grant = dict(ctx.options, role=ctx.role, rid="rid", identity=ctx.identity)
    seen = []

    async def review(payload, policy):
        seen.append(payload)
        return "allow"

    args = dict(type="confirm", content="请确认", outbound=dict(to=SENDER, parts="周三。"))
    result = await assess("opa_notify", args, grant, review, tool_call_id="notify")
    assert not seen
    assert result["action"] == "confirm"
