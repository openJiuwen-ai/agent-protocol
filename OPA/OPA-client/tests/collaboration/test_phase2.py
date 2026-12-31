"""Adversarial and functional checks at the extended Client dispatch boundary."""
import asyncio
import base64
from dataclasses import replace
import hashlib
import json
import os
import time
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings
import pytest_asyncio
import yaml

from fixture_service import A, B, IDS, LOAN, NODES, Peer, TEST, c, settings, synthetic
from phase2_peer import ExtendedPeer, Owner
from test_collaboration import Transport
from opa_gateway_plugins.collaboration.bridge import Execution, WaitingPoint, envelope
from opa_tool_common.collaboration.extended import RECEPTION, schema
from opa_gateway_plugins.collaboration.extended.actions import scope_for
from opa_tool.collaboration.extended.review import assess
from opa_gateway_plugins.native_gateway.runtime import OPARuntime

SENDER = "linyue-work/jiuwen@bank.example"
TARGET = dict(to=B, profile_id=IDS[TEST])
LEGACY_TARGET = dict(to="sunlan-work", cardName=TEST)


class Scripted(ExtendedPeer):
    """A deterministic subrequest that needs input before it can finish."""
    async def _tool(self, req, context):
        args = req.arguments
        if req.tool_name == "opa_reply" and args.get("type") == "ask":
            return c.ToolResult(payload=dict(receipt="accepted", task_state="input_required"))
        if req.tool_name == "opa_send":
            assert any(i.used for i in self.inbox.values())
            if "task" not in args:
                return c.ToolResult(payload=dict(TARGET, status="needs_input", task="tsk_child", question="时间？"))
            return c.ToolResult(payload=dict(TARGET, task="tsk_child", status="replied",
                                reply=dict(kind="reply", parts=[dict(type="text", text="已约")])))
        if req.tool_name == "opa_task" and not args:
            return c.ToolResult(payload=dict(tasks=[dict(TARGET, state="input_required", task=t)
                                      for t in ("tsk_child", "tsk_other")]))
        if req.tool_name == "opa_find":
            return c.ToolResult(payload=self.directory.result("opa_find", [dict(agent_id=B, profile_id=p) for p in IDS.values()]))
        return await super()._tool(req, context)


@pytest_asyncio.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.setenv("OPA_BINDING_DIR", str(tmp_path/"grants"))
    monkeypatch.setenv("OPA_BINDING_KEY", uuid4().hex)
    user = "hdsunlan"
    runtime = OPARuntime(settings(tmp_path, user, "sunlan-work"), Scripted, synthetic)
    await runtime.configure(enqueue_message=None)
    runtime.bind_client(Transport())
    await runtime.start()
    owner = Owner(user)
    runtime.register_web(owner)
    await owner.login()
    runtime.test_owner = owner
    try:
        yield runtime
    finally:
        await runtime.close()
        NODES.clear()


def secretary(app, *, origin="owner", forward="domain", task="tsk_parent", policy=None):
    profile = dict(forward=dict(max_children=1, targets=[LEGACY_TARGET]),
                   disclosure=dict(deny=["机密"], softdeny=["工资"]),
                   resources=dict(read=["a.txt", "dir/b.txt"], write=["a.txt"], commands=["line_count"],
                                  max_changed_lines=3, session_tools=["secretary_read"]))
    _, trusted = app.policies.profile(app.connection.active.principal, LOAN)
    profile.update({k: trusted[k] for k in ("reply", "trusted_user_turns", "disclosure")})
    profile.update(policy or {})
    turn = c.TurnRef(turn_id="turn1", conversation_id="cnv_x", card_name=LOAN,
                     task=task, message_id="msg_a", origin=origin)
    message = {"origin": origin, "from": {"agent": SENDER}, "label": {"forward": forward}}
    opts = scope_for(profile, message, root=app.store.root, deadline=time.time()+100,
                     permitted_targets=frozenset([B]), directory=app.service.directory,
                     caller={"to": SENDER})
    opts["reply_context"] = app.hook.actions.replies.bind(
        "sid", "identity", turn, dict(message, seq=1, parts="请问信贷咨询时间？"))
    return Execution(app.connection.active, "sid", "identity", time.time()+30, turn, SENDER, options=opts)


async def proof_for(app, ctx, name, args, rid, verdict):
    async def reviewer(payload, policy):
        assert all("bytes" not in part for part in payload.get("parts", ()))
        if verdict == "timeout":
            raise TimeoutError()
        return verdict
    grant = dict(ctx.options, role=ctx.role, identity=ctx.identity, rid=rid, deadline=ctx.deadline,
                 continuations=app.hook.actions.limits.continuations(ctx))
    try:
        proof = await assess(name, args, grant, reviewer, tool_call_id=rid)
    except PermissionError:
        return None
    if proof:
        proof["tag"] = app.bindings.review_tag(ctx.sid, proof["fingerprint"], proof["action"])
    return proof


async def call(app, ctx, name, args, *, verdict="allow", proof_args=None, verify=lambda: None, native_ok=False):
    rid = uuid4().hex
    proof = await proof_for(app, ctx, name, proof_args or args, rid, verdict)
    point = WaitingPoint(name, rid, rid, rid)
    cid, answer = await app.hook.answer(ctx, rid, point, args, verify, proof, native_ok=native_ok)
    await app.hook.actions.approvals.settle(ctx.sid, "consumed", cid)
    return json.loads(answer["result"]["content"][0]["text"])


async def pending(app):
    web = app.test_owner
    async with asyncio.timeout(2):
        while True:
            web.changed.clear()
            response = await web.rpc("snapshot")
            assert response["ok"]
            for item in response["payload"]["items"]:
                if item["type"] != "notice":
                    assert "private_locator" not in item
                    return item
            await web.changed.wait()


async def decide(app, work, **params):
    task = asyncio.create_task(work)
    item = await pending(app)
    response = await app.test_owner.rpc("action", interaction_id=item["interaction_id"], **params)
    assert response["ok"]
    return await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_unsupported_extra_tools_fail_closed(app):
    class Strict(Peer):
        async def dispatch(self, req, ctx):
            if isinstance(req, c.ToolRequest):
                assert isinstance(ctx, c.ToolContext)
                if req.tool_name not in ("opa_send", "opa_find", "opa_reply", "opa_task"):
                    raise c.ContractError("bad_request")
            elif not isinstance(req, (c.LoginRequest, c.ConnectionEvent)):
                raise c.ContractError("bad_request")
            return await super().dispatch(req, ctx)

    cfg = app.config.copy()
    runtime = OPARuntime(cfg, Strict, synthetic)
    await runtime.configure(enqueue_message=None)
    runtime.bind_client(Transport())
    await runtime.start()
    try:
        owner = Owner("hdsunlan")
        runtime.register_web(owner)
        await owner.login()
        ctx = secretary(runtime)
        tc = runtime.hook._host_context(ctx, "strict")
        async with runtime.hook.actions.limits.meter(ctx, tc) as observe:
            observe({"usage": {"total_tokens": 5}})
        assert runtime.store.one("SELECT tokens FROM usage WHERE id=?", tc.call_id)[0] == 5
        assert not (await owner.rpc("snapshot"))["ok"]
        assert "error" in await call(runtime, ctx, "opa_reply", {"content": "工资"})
        assert not runtime.service.calls
        # Even a scope-matching reply fails closed if Service has no confirmation channel.
        assert "error" in await call(runtime, ctx, "opa_reply", {"content": "周三。"})
        assert not runtime.service.calls
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_one_hop_continuation_find_close_and_fanout(app):
    ctx = secretary(app)
    assert set(secretary(app, origin="secretary").options["tools"]) == RECEPTION
    for label in ("none", "group"):
        assert "opa_send" not in secretary(app, forward=label).options["tools"]
    query = await call(app, ctx, "opa_find", dict(intent="查询"))
    assert [x["profile_id"] for x in query["cards"]] == [IDS[TEST]]
    send = dict(TARGET, parts="预约")
    for invalid in [dict(send, allow_forward=False), dict(send, profile_id=IDS[LOAN]), dict(send, task="tsk_other")]:
        assert "error" in await call(app, ctx, "opa_send", invalid)
    assert not app.service.inbox
    first = await decide(app, call(app, ctx, "opa_send", send), decision="approve")
    assert first["status"] == "needs_input"
    assert [r["task"] for r in (await call(app, ctx, "opa_task", {}))["tasks"]] == ["tsk_child"]
    other = secretary(app, task="tsk_other")
    assert "error" in await call(app, other, "opa_task", dict(task="tsk_child"))
    assert "error" in await call(app, other, "opa_close", TARGET)
    follow = dict(task=first["task"], parts="周三", to=TARGET["to"])
    assert "error" in await call(app, ctx, "opa_send", dict(follow, to="wrong"))
    assert "error" in await call(app, other, "opa_send", follow)
    result = await decide(app, call(app, ctx, "opa_send", follow), decision="approve")
    assert result["status"] == "replied" and app.service.sent[-1].arguments["profile_id"] == IDS[TEST]
    assert "error" in await call(app, ctx, "opa_send", follow)
    assert "error" in await call(app, ctx, "opa_send", send)
    assert (await call(app, ctx, "opa_close", TARGET))["closed"]
    assert len([r for r in app.service.sent if r.tool_name == "opa_send"]) == 2


@pytest.mark.asyncio
async def test_reply_ask_and_owner_question(app):
    ctx = secretary(app)
    notice = await call(app, ctx, "opa_notify", dict(type="notice", content="已收到"))
    assert notice["accepted"]
    reply = await decide(app, call(app, ctx, "opa_notify", dict(type="ask", content="时间？")), answer="下午")
    assert reply["answer"] == "下午"
    question = dict(type="ask", content="哪天？", missing=[dict(path="date", required=True)])
    res = await decide(app, call(app, ctx, "opa_reply", question), decision="approve")
    assert res["task_state"] == "input_required"
    assert "error" in await call(app, ctx, "opa_reply", dict(question, type="final"))
    assert "error" in await call(app, ctx, "opa_reply", dict(question, missing=[dict(path="机密", required=True)]))


@pytest.mark.asyncio
async def test_review_binds_request_and_fails_closed(app):
    ctx = secretary(app)
    safe = {"content": "周三。"}
    assert "error" in await call(app, ctx, "opa_reply", safe, proof_args={"content": "已换内容"})
    # A reviewer opinion is not an outbound grant. A stale signed allow cannot bypass Hook.
    rid = uuid4().hex
    proof = await proof_for(app, ctx, "opa_reply", safe, rid, "allow")
    proof.update(action="allow", tag=app.bindings.review_tag(ctx.sid, proof["fingerprint"], "allow"))
    _, blocked = await app.hook.answer(ctx, rid, WaitingPoint("opa_reply", rid, rid, rid), safe, lambda: None, proof)
    assert blocked["result"]["is_error"]
    assert "error" in await call(app, ctx, "opa_reply", {"content": "机密"})
    assert not app.service.inbox
    for verdict in ("timeout", "unexpected", "confirm"):
        result = await decide(app, call(app, ctx, "opa_reply", safe, verdict=verdict), decision="decline")
        assert "error" in result
    # A prior denied decision remains binding for its original turn.
    new_turn = replace(ctx, turn=replace(ctx.turn, turn_id="next", message_id="msg_b"))
    assert "error" in await call(app, new_turn, "opa_reply", safe)
    fresh = app.hook.actions.replies.bind(ctx.sid, ctx.identity, new_turn.turn, dict(seq=1, parts="什么时候？"))
    new_turn = replace(new_turn, options=dict(ctx.options, reply_context=fresh))
    ok = await decide(app, call(app, new_turn, "opa_reply", safe), decision="approve")
    assert ok["task_state"] == "completed" and app.service.sent[0].arguments == safe


@pytest.mark.asyncio
async def test_web_owner_checks_tampering_and_replay(app):
    ctx = secretary(app)
    owner = app.test_owner
    task = asyncio.create_task(call(app, ctx, "opa_reply", {"content": "工资"}))
    item = await pending(app)
    assert item["type"] == "confirm" and SENDER in item["content"] and "工资" in item["content"]
    key = item["interaction_id"]
    owner.peer.verified_user_id = "hdlinyue"
    assert not (await owner.rpc("snapshot"))["ok"]
    owner.peer.verified_user_id = "hdsunlan"
    data = dict(interaction_id=key, decision="approve")
    for extra in [dict(scope="session"), dict(session_id="other"), dict(answer="forged")]:
        assert not (await owner.rpc("action", **data, **extra))["ok"]
    app.service.inbox[key].data["outbound"]["parts"][0]["text"] = "被篡改"
    assert (await owner.rpc("action", **data))["ok"]
    assert not (await owner.rpc("action", **data))["ok"]
    assert "error" in await task
    assert not app.service.sent
    assert (await owner.rpc("status", interaction_id=key))["payload"]["state"] == "failed"


@pytest.mark.asyncio
async def test_explicit_confirmation_binds_current_target_and_content(app):
    ctx = secretary(app)
    notify = dict(type="confirm", content="确认外发", outbound=dict(to=SENDER, parts="工资"))
    assert "error" in await call(app, ctx, "opa_notify", dict(notify, outbound=dict(to="other", parts="工资")))
    approved = await decide(app, call(app, ctx, "opa_notify", notify), decision="approve")
    result = await call(app, ctx, "opa_reply", dict(content="工资"))
    assert result["receipt"] == "accepted"
    assert app.service.inbox[approved["interaction_id"]].used
    again = await decide(app, call(app, ctx, "opa_reply", dict(content="工资")), decision="decline")
    assert "error" in again
    await decide(app, call(app, ctx, "opa_notify", notify), decision="approve")
    changed = await decide(app, call(app, ctx, "opa_reply", dict(content="工资变更")), decision="decline")
    assert "error" in changed


@pytest.mark.asyncio
async def test_attachment_checks_and_frozen_metadata(app):
    data = b"example attachment"
    part = dict(type="file", name="memo.txt", mime="text/plain", size=len(data),
                sha256=hashlib.sha256(data).hexdigest(), bytes=base64.b64encode(data).decode())
    for bad in [dict(part, name="../memo"), dict(part, size=0), dict(part, sha256="0"*64),
                dict(part, ref="opa-file://tenant/f_ab")]:
        with pytest.raises(ValueError):
            schema.check("opa_send", dict(TARGET, parts=[bad]))
    ref = dict(part, ref="opa-file://tenant/f_ab")
    del ref["bytes"]
    with pytest.raises(ValueError):
        schema.check("opa_send", dict(TARGET, parts=[ref]))
    ctx = secretary(app)
    work = asyncio.create_task(call(app, ctx, "opa_reply", dict(content=[part])))
    item = await pending(app)
    assert part["bytes"] not in item["content"] and part["sha256"] in item["content"]
    await app.test_owner.rpc("action", interaction_id=item["interaction_id"], decision="decline")
    assert "error" in await work and not app.service.sent


@pytest.mark.asyncio
async def test_approved_operation_rechecks_authority(app):
    ctx = secretary(app)
    def verify():
        if any(item.future.done() for item in app.service.inbox.values()):
            raise PermissionError("policy revoked")
    with pytest.raises(PermissionError, match="revoked"):
        await decide(app, call(app, ctx, "opa_reply", dict(content="工资"), verify=verify), decision="approve")
    assert not app.service.sent and not app.hook.actions.approvals.pending


@pytest.mark.asyncio
async def test_guarded_workspace_line_budget_and_no_shell(app):
    ctx = secretary(app)
    args = dict(path="a.txt", text="one\ntwo\n")
    assert "error" in await call(app, ctx, "secretary_write", args)
    assert not app.service.inbox  # No fabricated native permissions.
    assert not (app.store.root/"a.txt").exists()
    ctx.options["resources"]["preapproved"] = ["secretary_write", "secretary_read", "secretary_command"]
    assert "error" in await call(app, ctx, "secretary_write", args)  # preapproved cannot override
    assert (await call(app, ctx, "secretary_write", args, native_ok=True))["changed_lines"] == 2
    assert (await call(app, ctx, "secretary_read", dict(path="a.txt")))["text"] == args["text"]
    assert (await call(app, ctx, "secretary_command", dict(path="a.txt", command="line_count")))["count"] == 2
    for command in ("word_count", "line_count; echo hello"):
        assert "error" in await call(app, ctx, "secretary_command", dict(path="a.txt", command=command))
    assert (await call(app, ctx, "secretary_write", dict(args, text="one\n"), native_ok=True))["changed_lines"] == 1
    assert "error" in await call(app, ctx, "secretary_write", args, native_ok=True)
    assert (app.store.root/"a.txt").read_text() == "one\n"
    for path in ("../a.txt", "/etc/passwd", ".hidden", "dir//b.txt", "dir/../a.txt"):
        ctx.options["resources"]["read"].append(path)
        assert "error" in await call(app, ctx, "secretary_read", dict(path=path))
    (app.store.root/"dir").symlink_to(app.store.root.parent)
    assert "error" in await call(app, ctx, "secretary_read", dict(path="dir/b.txt"))
    os.link(app.store.root/"a.txt", app.store.root/"hard.txt")
    assert "error" in await call(app, ctx, "secretary_read", dict(path="a.txt"))


@pytest.mark.asyncio
async def test_task_and_daily_budget_and_missing_usage(app):
    ctx = secretary(app, policy=dict(budget=dict(task_tokens=10, daily_tokens=12)))
    limits = app.hook.actions.limits
    tc = app.hook._host_context(ctx, "one")
    async with limits.meter(ctx, tc) as record:
        record(dict(usage=dict(total_tokens=7)))
        record(dict(usage=dict(total_tokens=7)))
    assert limits.remaining(ctx)[3] == 3
    with pytest.raises(PermissionError):
        async with limits.meter(ctx, replace(tc, call_id="two")) as record:
            record(dict(usage=dict(total_tokens=4)))
    second = replace(ctx, turn=replace(ctx.turn, task="tsk_2"))
    assert limits.remaining(second)[3] == 1
    with pytest.raises(PermissionError, match="missing host"):
        async with limits.meter(second, replace(tc, call_id="three")):
            pass
    with pytest.raises(PermissionError, match="missing host"):
        limits.remaining(second)
    assert app.store.one("SELECT COUNT(*) FROM usage")[0] == 3


@pytest.mark.asyncio
async def test_active_timeout_and_session_approvals(app):
    ctx = secretary(app, policy=dict(budget=dict(task_ms=5)))
    limits = app.hook.actions.limits
    with pytest.raises(TimeoutError):
        async with limits.meter(ctx, app.hook._host_context(ctx, "timed")):
            await asyncio.sleep(.05)
    assert app.store.one("SELECT active_ms FROM usage")[0] >= 4


def permission_event(request, args):
    return dict(source="permission_interrupt", request_id=request, kind="permission", interrupt_id="i_"+request,
                questions=[dict(card_id=request, question="操作授权", tool_payload=args,
                                options=[dict(value=v) for v in ("allow_once","session_allow","always_allow","reject")])])


@pytest.mark.asyncio
async def test_permission_recovery_scope_and_revoke(app):
    ctx = secretary(app)
    owner, hook = app.test_owner, app.hook
    async def run(call_id):
        args = dict(path="a.txt")
        event = permission_event(call_id, args)
        with hook.bindings.activate(ctx, call_id):
            grant = WorkerBindings().read(ctx.sid, call_id)
            WorkerBindings().record_tool(grant, call_id, "secretary_read", args)
            with pytest.raises(PermissionError):
                hook.bindings.permission(ctx, call_id, permission_event(call_id, {"path": "b.txt"}))
            event = hook.bindings.permission(ctx, call_id, event)
        tc = hook._host_context(ctx, call_id, call_id, event["interrupt_id"])
        params = await hook.actions.approvals.native(ctx, tc, event, lambda: None)
        await hook.actions.approvals.settle(ctx.sid, "consumed", tc.call_id)
        return params
    params = await decide(app, run("one"), decision="approve", scope="session")
    assert params["request_id"] == "one" and params["answers"][0]["card_id"] == "one"
    assert params["answers"][0]["selected_options"] == ["allow_once"]
    assert (await asyncio.wait_for(run("two"), 1))["answers"][0]["selected_options"] == ["allow_once"]
    grants = (await owner.rpc("grants"))["payload"]["items"]
    assert len(grants) == 1
    assert (await owner.rpc("revoke", interaction_id=grants[0]["interaction_id"]))["ok"]
    denied = await decide(app, run("three"), decision="decline")
    assert denied["answers"][0]["selected_options"] == ["reject"]
    assert not list(hook.bindings.root.glob("*.tool"))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "wrong_call", "wrong_args", "duplicate", "stale"])
async def test_native_resume_requires_match_and_consumption(app, fault):
    ctx = secretary(app)
    req = envelope("chat.send", "hdsunlan", ctx.sid, query="test")
    transport = app.client
    calls = []

    async def stream(env):
        def emit(event_type, **fields):
            source = NS(session_id=ctx.sid, request_id=env.request_id, target=transport.target)
            payload = NS(request_id=env.request_id, is_complete=False, payload=dict(event_type=event_type, **fields))
            return NS(source=source, payload=payload)
        calls.append(env)
        if len(calls) == 1 or fault == "duplicate":
            grant = WorkerBindings().read(ctx.sid, env.request_id)
            args = dict(path="a.txt")
            WorkerBindings().record_tool(grant, "call", "secretary_read", args)
            yield emit("chat.ask_user_question", **permission_event("call", args))
        elif fault != "missing":
            assert env.params["answers"][0]["selected_options"] == ["allow_once"]
            assert env.params["request_id"] == "call" and env.params["interrupt_id"] == "i_call"
            if fault == "wrong_call":
                yield emit("chat.tool_result", tool_name="secretary_read", tool_call_id="other")
            else:
                yield emit("chat.client_tool_request", tool_name="secretary_read", request_id="call",
                           arguments=dict(path="b.txt"), interrupt_id="intr", source="client_tool_interrupt")
        yield emit("chat.final")

    transport.send_sourced_stream = stream
    async def consume():
        def verify():
            if fault == "stale" and any(e.future.done() for e in app.service.inbox.values()):
                raise PermissionError("stale")
        return [x async for x in app.hook.stream(ctx, req, verify)]

    with pytest.raises((PermissionError, ConnectionError)):
        await decide(app, consume(), decision="approve")
    assert len(calls) == (1 if fault == "stale" else 2)
    key, = app.service.inbox
    assert app.hook.actions.approvals.status(ctx.connection.principal, key) == "failed"
    assert not app.service.sent


@pytest.mark.asyncio
async def test_real_host_token_shape_no_double_charge(app):
    ctx = secretary(app, policy=dict(budget=dict(task_tokens=100, daily_tokens=200)))
    limits = app.hook.actions.limits
    def counters(n):
        return dict(input_tokens=10*n, output_tokens=2*n, input_calls=n, output_calls=n, calls_total=n)
    for index, revision in enumerate([1, 1, 2]):
        async with limits.meter(ctx, app.hook._host_context(ctx, str(index))) as observe:
            observe(dict(event_type="chat.usage_summary", session_usage=dict(revision=revision, session_id=ctx.sid,
                         main=counters(revision), others=counters(0))))
    with app.store.transaction() as db:
        assert [row[0] for row in db.execute("SELECT tokens FROM usage ORDER BY rowid")] == [12, 0, 12]
    assert limits.remaining(ctx)[3] == 76


@pytest.mark.asyncio
async def test_policy_and_web_expiry_and_offline_owner(app):
    for policy in [dict(disclosure=dict(semantic="yes")), dict(budget=dict(tokens=3)),
                   dict(resources=dict(read="a.txt")), dict(forward=dict(max_children=True))]:
        with pytest.raises(ValueError):
            secretary(app, policy=policy)
    ctx = secretary(app)
    owner = app.test_owner
    split = [dict(type="text", text=t) for t in ("机","密")]
    assert "error" in await call(app, ctx, "opa_reply", dict(content=split))
    assert not app.service.inbox
    owner.peer.closed = True
    assert not (await owner.rpc("snapshot"))["ok"]
    owner.peer.closed = False
    expired = replace(ctx, deadline=time.time()-1)
    assert "error" in await call(app, expired, "opa_notify", dict(type="notice", content="不可创建"))
    assert not app.service.inbox


@pytest.mark.asyncio
async def test_owner_cannot_enable_default_forwarding_without_an_explicit_grant(app):
    ctx = Execution(app.connection.active, "owner-session", "owner", time.time()+10, options=scope_for({}))
    args = dict(TARGET, parts="需确认的主人委托")
    before = len(app.service.requests)
    for verdict in ("allow", "confirm", "deny", "timeout"):
        value = await call(app, ctx, "opa_send", args, verdict=verdict)
        assert value["error"]["reason"] == "not_permitted"
    assert not app.service.inbox and not app.service.sent
    assert not [r for r, _ in app.service.requests[before:] if not isinstance(r, c.ConnectionEvent)]


def scoped_owner(app, tmp_path, *, semantic=True):
    active = app.connection.active
    rule = dict(agent=active.principal.agent, to="linyue-work", card="林悦"+TEST, scope="仅询问测试时间")
    policy = dict(profiles={}, disclosure=dict(semantic=semantic, deny=["密钥"], softdeny=["工资"]),
                  send=[rule, dict(rule, card="林悦"+LOAN, scope="仅询问信贷时间"),
                        dict(rule, agent="other", scope="他人的权限")])
    app.policies.path = tmp_path / "owner.yaml"
    app.policies.path.write_text(yaml.safe_dump(policy))
    opts = scope_for(policy, owner_agent=active.principal.agent)
    ctx = Execution(active, "owner-session", "owner", time.time()+30, options=opts)
    return ctx, dict(to=A, profile_id=IDS[TEST], parts="请问周五有空测试吗？", allow_forward=False)


@pytest.mark.asyncio
async def test_owner_preserves_wording_without_calling_reviewer(app, tmp_path, monkeypatch):
    ctx, args = scoped_owner(app, tmp_path)
    seen = []

    async def reviewer(payload, policy):
        seen.append(payload)
        return "allow"

    async def dispatch(req, tc):
        assert req.arguments == args
        return c.ToolResult(payload=dict(to=args["to"], profile_id=IDS[TEST], task="tsk_time",
                                         status="needs_input", question="几点？"))

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    rid = uuid4().hex
    with app.bindings.activate(ctx, rid):
        grant = WorkerBindings().read(ctx.sid, rid)
        assert {r["agent"] for r in grant["send_scopes"]} == {ctx.connection.principal.agent}
        proof = await assess("opa_send", args, grant, reviewer, tool_call_id=rid)
    assert not seen and proof["action"] == "allow"
    assert "send_scopes" not in ctx.options["disclosure"]
    proof["tag"] = app.bindings.review_tag(ctx.sid, proof["fingerprint"], proof["action"])
    _, answer = await app.hook.answer(ctx, rid, WaitingPoint("opa_send", rid, rid, rid),
                                      args, lambda: None, proof)
    assert json.loads(answer["result"]["content"][0]["text"])["task"] == "tsk_time"


@pytest.mark.asyncio
async def test_owner_scope_never_replaces_checks_or_consent(app, tmp_path):
    ctx, args = scoped_owner(app, tmp_path)
    for change in (dict(to="other"), dict(profile_id="unknown"), dict(allow_forward=True),
                   dict(parts="工资"), dict(parts="密钥"),
                   dict(parts=[dict(type="data", schema="calendar", data={})])):
        assert "error" in await call(app, ctx, "opa_send", dict(args, **change))
    for change in (dict(parts="改写后的正文"), dict(profile_id=IDS[LOAN])):
        assert "error" in await call(app, ctx, "opa_send", dict(args, **change), proof_args=args)
    with pytest.raises(PermissionError):
        app.policies.authorize(ctx, "opa_send", args)  # No authenticated review.
    app.policies.path.write_text("profiles: {}\nsend: []\n")
    assert "error" in await call(app, ctx, "opa_send", args)
    assert not app.service.sent and not app.service.inbox


@pytest.mark.asyncio
@pytest.mark.parametrize("semantic", [True, False])
async def test_direct_owner_send_without_disclosure_scopes(app, tmp_path, monkeypatch, semantic):
    ctx, args = scoped_owner(app, tmp_path, semantic=semantic)
    data = app.policies._read()
    data.pop("send")
    app.policies.path.write_text(yaml.safe_dump(data))
    ctx = replace(ctx, options=scope_for(data, owner_agent=ctx.connection.principal.agent))
    sent = []

    async def dispatch(req, tc):
        sent.append(req.arguments)
        return c.ToolResult(payload=dict(to=args["to"], profile_id=IDS[TEST], task="tsk_time",
                                         status="needs_input", question="几点？"))

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    assert "error" in await call(app, ctx, "opa_send", dict(args, allow_forward=True))
    assert (await call(app, ctx, "opa_send", args, verdict="deny"))["status"] == "needs_input"
    assert sent == [args] and not app.service.inbox


@pytest.mark.asyncio
async def test_owner_literal_authorization_is_not_silently_widened(app, tmp_path):
    ctx, args = scoped_owner(app, tmp_path)
    policy = app.policies._read()
    rule = policy["send"][0]
    rule["text"] = [args["parts"]]
    with pytest.raises(ValueError):
        scope_for(policy, owner_agent=rule["agent"])
    del rule["scope"]
    app.policies.path.write_text(yaml.safe_dump(policy))
    with pytest.raises(ValueError, match="migrate"):
        scope_for(policy, owner_agent=rule["agent"])
    with pytest.raises(ValueError, match="migrate"):
        app.policies.authorize(ctx, "opa_send", args, review="allow")
    assert not app.service.sent


@pytest.mark.asyncio
async def test_stale_web_response_not_disclosed_after_disconnect(app, monkeypatch):
    owner = app.test_owner
    original = app.service.dispatch

    async def delayed(req, context):
        response = await original(req, context)
        if isinstance(req, dict) and req["type"] == "snapshot":
            owner.peer.closed = True
        return response

    await call(app, secretary(app), "opa_notify", dict(type="notice", content="仅限原连接"))
    monkeypatch.setattr(app.service, "dispatch", delayed)
    result = await owner.rpc("snapshot")
    assert not result["ok"] and "仅限原连接" not in str(result)


@pytest.mark.asyncio
async def test_uncertain_review_is_never_retried_or_sent(app):
    ctx = secretary(app)
    attempts = []

    async def unknown(req, tc):
        attempts.append((req, tc))
        raise c.ContractError("unavailable", retryable=True)

    app.hook.actions.approvals.dispatch = unknown
    result = await call(app, ctx, "opa_reply", dict(content="工资"))
    assert result["error"]["retryable"] is False
    (req, tc), = attempts
    assert req.tool_name == "opa_notify" and req.arguments["type"] == "confirm"
    assert tc.turn == ctx.turn and not app.service.sent
