"""Batch scheduling at the real extended Hook boundary with an in-process Service."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings
import yaml

from fixture_service import IDS, OTHER
from test_phase2 import LEGACY_TARGET, app, c, LOAN, TARGET, TEST, pending, permission_event, scoped_owner, secretary
from opa_gateway_plugins.collaboration.bridge import WaitingPoint, envelope
from opa_gateway_plugins.collaboration.extended.actions import scope_for
from opa_gateway_plugins.collaboration.extended.batch import blocked_calls
from opa_tool.collaboration.extended.review import assess

pytestmark = pytest.mark.asyncio


def point(name, key):
    return WaitingPoint(name, key, "interrupt-" + key, None)


def payload(answer):
    return json.loads(answer["result"]["content"][0]["text"])


def owner_pair(app, tmp_path):
    ctx, first = scoped_owner(app, tmp_path)
    policy = app.policies._read()
    policy["send"][1].update(to="other-work", card="其他"+LOAN)
    app.policies.path.write_text(yaml.safe_dump(policy))
    ctx = replace(ctx, options=scope_for(policy, owner_agent=ctx.connection.principal.agent))
    return ctx, first, dict(first, to=OTHER, profile_id=IDS[LOAN], parts="咨询时间？")


async def proof(app, ctx, rid, waiting, args, verdict="allow"):
    async def review(payload, policy):
        if verdict == "timeout":
            raise TimeoutError()
        return verdict
    grant = dict(ctx.options, role=ctx.role, identity=ctx.identity, rid=rid)
    item = await assess(waiting.name, args, grant, review, tool_call_id=waiting.call_key)
    if item:
        item["tag"] = app.bindings.review_tag(ctx.sid, item["fingerprint"], item["action"])
    return item


def send_result(req, tc):
    return c.ToolResult(payload=dict(to=req.arguments["to"], profile_id=req.arguments["profile_id"],
                                    task="tsk_" + tc.request_id, status="needs_input", question="几点？"))


async def test_two_sends_overlap_and_resume_once_in_input_order(app, tmp_path, monkeypatch):
    ctx, first, second = owner_pair(app, tmp_path)
    plan = {point("opa_send", "a"): first, point("opa_send", "b"): second}
    gate, done, resumes = asyncio.Event(), [], []

    async def dispatch(req, tc):
        if tc.request_id == "a":
            await asyncio.wait_for(gate.wait(), 2)
        else:
            gate.set()
        done.append((tc.request_id, tc.call_id))
        return send_result(req, tc)

    async def stream(env):
        def emit(kind, **data):
            source = NS(target=app.client.target, session_id=ctx.sid, request_id=env.request_id)
            chunk = NS(request_id=env.request_id, is_complete=False, payload=dict(event_type=kind, **data))
            return NS(source=source, payload=chunk)
        if "answers" not in env.params:
            waiting = []
            for p, args in plan.items():
                review = await proof(app, ctx, env.request_id, p, args)
                ids = dict(request_id=p.request_id, interrupt_id=p.interrupt_id)
                waiting.append(ids)
                yield emit("chat.client_tool_request", **ids, source="client_tool_interrupt",
                           tool_name=p.name, arguments=args, client_tool={"opa_review": review})
            yield emit("execution.status", state="waiting_client_tools", pending_client_tools=waiting[::-1])
        else:
            resumes.append(env.params["answers"])
            for p in reversed(plan):
                yield emit("chat.tool_result", tool_name=p.name, tool_call_id=p.call_key)
            yield emit("chat.final", content="done")

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    monkeypatch.setattr(app.client, "send_sourced_stream", stream)
    env = envelope("chat.send", "hdsunlan", ctx.sid, query="test")
    chunks = [chunk async for chunk in app.hook.stream(ctx, env, lambda: None)]
    assert [x.payload["event_type"] for x in chunks] == ["chat.tool_result", "chat.tool_result", "chat.final"]
    assert all(x.request_id == env.request_id for x in chunks)
    assert [key for key, _ in done] == ["b", "a"]
    assert len({cid for _, cid in done}) == 2
    answers, = resumes
    assert [(a["request_id"], a["interrupt_id"], payload(a)["task"]) for a in answers] == [
        ("a", "interrupt-a", "tsk_a"), ("b", "interrupt-b", "tsk_b")]
    for _, cid in done:
        assert app.store.one("SELECT state FROM calls WHERE id=?", cid)[0] == "consumed"


async def test_same_parameters_cannot_reuse_another_calls_review(app, tmp_path, monkeypatch):
    ctx, args = scoped_owner(app, tmp_path)
    a, b, rid = point("opa_send", "a"), point("opa_send", "b"), uuid4().hex
    reviewed = await proof(app, ctx, rid, a, args)
    async def unexpected(*args):
        pytest.fail("reused review or duplicate submission reached Service")
    monkeypatch.setattr(app.hook.actions, "dispatch", unexpected)
    _, rejected = await app.hook.answer(ctx, rid, b, args, lambda: None, reviewed)
    assert payload(rejected)["error"]["reason"] == "not_permitted"
    rid = uuid4().hex
    pair = {a: args, b: args}
    proofs = {p: await proof(app, ctx, rid, p, args) for p in pair}
    results = await app.hook._batch(ctx, rid, pair, lambda: None, proofs, None)
    assert all(ans["result"]["is_error"] for _, ans in results)


async def test_same_envelope_native_cards_remain_distinct(app):
    ctx, rid = secretary(app), uuid4().hex
    args = {"a": {"path": "a.txt"}, "b": {"path": "dir/b.txt"}}
    with app.bindings.activate(ctx, rid):
        grant = WorkerBindings().read(ctx.sid, rid)
        for key, value in args.items():
            WorkerBindings().record_tool(grant, key, "secretary_read", value)
        with pytest.raises(PermissionError):
            WorkerBindings().record_tool(grant, "a", "secretary_read", args["b"])
        with pytest.raises(PermissionError):
            app.bindings.permission(ctx, rid, permission_event("a", args["b"]))
        for key in ("b", "a"):
            event = app.bindings.permission(ctx, rid, permission_event(key, args[key]))
            assert event["tool_args"] == args[key]
    assert not list(app.bindings.root.glob("*.tool"))


async def test_conflicting_writes_rejected_without_losing_independent_queries(app, tmp_path, monkeypatch):
    ctx, a, b = owner_pair(app, tmp_path)
    rid = uuid4().hex
    events = {point("opa_send", "a"): a,
              point("opa_close", "c"): dict(to=a["to"], profile_id=a["profile_id"]),
              point("opa_send", "b"): b, point("opa_find", "q"): dict(intent="咨询")}
    dispatched = []

    async def dispatch(req, tc):
        dispatched.append(tc.request_id)
        if req.tool_name == "opa_find":
            return c.ToolResult(payload=dict(cards=[]))
        return send_result(req, tc)

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    proofs = {p: await proof(app, ctx, rid, p, args) for p, args in events.items()}
    results = await app.hook._batch(ctx, rid, events, lambda: None, proofs, None)
    assert sorted(dispatched) == ["b", "q"]
    assert [a["result"]["is_error"] for _, a in results] == [True, True, False, False]


@pytest.mark.parametrize("change", [dict(parts="密钥"), dict(parts="工资"), dict(allow_forward=True)])
async def test_denial_not_shared_between_sends(app, tmp_path, monkeypatch, change):
    ctx, a, b = owner_pair(app, tmp_path)
    rid = uuid4().hex
    events = {point("opa_send", "a"): a, point("opa_send", "b"): b}
    dispatched = []

    async def dispatch(req, tc):
        dispatched.append(tc.request_id)
        return send_result(req, tc)

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    b.update(change)
    proofs = {p: await proof(app, ctx, rid, p, args) for p, args in events.items()}
    results = await app.hook._batch(ctx, rid, events, lambda: None, proofs, None)
    assert dispatched == ["a"]
    assert payload(results[0][1])["task"] == "tsk_a"
    assert payload(results[1][1])["error"]["reason"] == "not_permitted"


@pytest.mark.parametrize("field", ["request_id", "interrupt_id", "tool_call_id"])
async def test_ambiguous_batch_ids_rejected_before_dispatch(app, tmp_path, field):
    ctx, _ = scoped_owner(app, tmp_path)
    a = WaitingPoint("opa_find", "a", "ia", "ca")
    b = replace(WaitingPoint("opa_find", "b", "ib", "cb"), **{field: getattr(a, field)})
    with pytest.raises(PermissionError, match="ambiguous"):
        await app.hook._batch(ctx, "rid", {a: dict(intent="a"), b: dict(intent="b")}, lambda: None, {}, None)
    assert not app.service.sent


@pytest.mark.parametrize("sibling", ["opa_send", "opa_notify", "opa_reply"])
async def test_reply_cannot_compete_with_other_effects(app, sibling):
    ctx, rid = secretary(app), uuid4().hex
    other = {"opa_send": dict(TARGET, parts="询问"),
             "opa_notify": dict(type="ask", content="问题"),
             "opa_reply": dict(type="ask", content="补问")}[sibling]
    batch = {point("opa_reply", "final"): dict(content="周三。"), point(sibling, "b"): other}
    proofs = {p: await proof(app, ctx, rid, p, args) for p, args in batch.items()}
    results = await app.hook._batch(ctx, rid, batch, lambda: None, proofs, None)
    assert all(a["result"]["is_error"] for _, a in results)
    assert not app.service.sent and not app.service.inbox


async def test_independent_confirmations_consume_only_matching_grant(app, monkeypatch):
    targets = [TARGET, dict(TARGET, profile_id=IDS[LOAN])]
    ctx = secretary(app, policy=dict(forward=dict(max_children=2, targets=[dict(LEGACY_TARGET, cardName=LOAN), LEGACY_TARGET])))
    requests = [dict(target, parts="周三有空吗？") for target in targets]
    approved = []

    async def ask(ctx, tc, kind, content, args, verify, **kwargs):
        assert not kwargs.get("implicit")
        approved.append(tc.request_id)
        return dict(approved=True, interaction_id="cfm_" + tc.request_id)

    async def dispatch(req, tc):
        return send_result(req, tc)

    monkeypatch.setattr(app.hook.actions.approvals, "ask", ask)
    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    for name, items in (("opa_notify", [dict(type="confirm", content="允许发送吗？", outbound=r)
                                         for r in requests]), ("opa_send", requests[::-1])):
        rid = uuid4().hex
        batch = {point(name, str(i)): v for i, v in enumerate(items)}
        proofs = {p: await proof(app, ctx, rid, p, args) for p, args in batch.items()}
        results = await app.hook._batch(ctx, rid, batch, lambda: None, proofs, None)
        assert not any(a["result"]["is_error"] for _, a in results)
    assert sorted(approved) == ["0", "1"]
    assert not app.hook.actions.approvals.confirmed.get(ctx.sid)


async def test_concurrent_child_reservations_obey_fanout(app):
    ctx = secretary(app)
    async def reserve(key):
        try:
            await asyncio.to_thread(app.hook.actions.limits.reserve_child, ctx, key)
            return True
        except PermissionError:
            return False
    assert sum(await asyncio.gather(reserve("a"), reserve("b"))) == 1


async def test_native_approval_only_unlocks_the_original_call(app):
    ctx = secretary(app)
    (app.store.root / "a.txt").write_text("private")
    args = dict(path="a.txt")
    args["text"] = "approved"
    events = {point("secretary_write", key): dict(args, path=key + ".txt") for key in ("a", "b")}
    ctx.options["resources"]["write"].append("b.txt")
    results = await app.hook._batch(ctx, uuid4().hex, events, lambda: None, {}, "b")
    assert [a["result"]["is_error"] for _, a in results] == [True, False]
    assert "private" not in str(results[0][1])
    assert payload(results[1][1])["changed_lines"] == 1
    assert (app.store.root / "a.txt").read_text() == "private"
    assert (app.store.root / "b.txt").read_text() == "approved"


async def test_conflicts_follow_original_task_and_card_on_continuation(app, tmp_path):
    ctx, a, b = owner_pair(app, tmp_path)
    limits = app.hook.actions.limits
    for key, args in (("tsk_a", a), ("tsk_b", b)):
        limits.remember(ctx, dict(to=args["to"], profile_id=args["profile_id"], task=key, status="needs_input"))
    send = point("opa_send", "s")
    task = point("opa_task", "t")
    close = point("opa_close", "c")
    other = point("opa_close", "d")
    continuation = dict(task="tsk_a", to=a["to"], parts="周三")
    close_a = dict(to=a["to"], profile_id=a["profile_id"])
    close_b = dict(to=b["to"], profile_id=b["profile_id"])
    events = {send: continuation, task: dict(task="tsk_a"), close: close_a, other: close_b}
    assert blocked_calls(ctx, events, limits) == {send, task, close}
    assert not blocked_calls(ctx, {send: continuation, task: dict(task="tsk_b")}, limits)
    assert not blocked_calls(ctx, {close: close_a, other: close_b}, limits)
    assert blocked_calls(ctx, {send: continuation, task: {}}, limits) == {send, task}


async def test_revocation_before_batch_resume_does_not_release_results(app, tmp_path, monkeypatch):
    ctx, _ = scoped_owner(app, tmp_path)
    available = True
    entries = []

    async def dispatch(req, tc):
        nonlocal available
        entries.append(tc.request_id)
        await asyncio.sleep(0)
        available = False
        return c.ToolResult(payload=dict(cards=[]))

    def verify():
        if not available:
            raise PermissionError("revoked")

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    queries = {point("opa_find", k): dict(intent=k) for k in ("a", "b")}
    with pytest.raises(PermissionError, match="revoked"):
        await app.hook._batch(ctx, "rid", queries, verify, {}, None)
    assert sorted(entries) == ["a", "b"]


@pytest.mark.parametrize("mode", ["local", "e2a"])
async def test_owner_budget_settles_last_interrupt_and_resets_next_turn(app, tmp_path, monkeypatch, mode):
    """An old Worker may request one more query after the last permitted answer."""
    from opa_gateway_plugins.collaboration import bridge
    from opa_gateway_plugins.collaboration.bindings import Bindings

    ctx, _, _ = owner_pair(app, tmp_path)
    monkeypatch.setenv("OPA_BINDING_MODE", mode)
    app.hook.bindings = binding = Bindings()
    calls, replies = [], []
    grants = []

    async def dispatch(req, tc):
        calls.append(tc.request_id)
        return c.ToolResult(payload={"tasks": []})

    async def stream(env):
        def emit(kind, **data):
            source = NS(target=app.client.target, session_id=ctx.sid, request_id=env.request_id)
            chunk = NS(request_id=env.request_id, is_complete=False, payload=dict(event_type=kind, **data))
            return NS(source=source, payload=chunk)
        if mode == "e2a":
            WorkerBindings().receive(ctx.sid, env.request_id, dict(env.params))
        grants.append(WorkerBindings().read(ctx.sid, env.request_id)["tools"])
        if "answers" in env.params:
            answer, = env.params["answers"]
            replies.append(payload(answer))
            yield emit("chat.tool_result", tool_name="opa_task", tool_call_id=answer["request_id"])
        if len(grants) > bridge.MAX_TOOL_ROUNDS + 1:
            yield emit("chat.final", content="waiting")
            return
        key = "call" + str(len(grants))
        ids = dict(request_id=key, interrupt_id="i-" + key)
        yield emit("chat.client_tool_request", **ids, source="client_tool_interrupt",
                   tool_name="opa_task", arguments={}, client_tool={})
        yield emit("execution.status", state="waiting_client_tools", pending_client_tools=[ids])

    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    monkeypatch.setattr(app.client, "send_sourced_stream", stream)
    for _ in range(2):
        env = envelope("chat.send", "hdsunlan", ctx.sid, query="test")
        chunks = [chunk async for chunk in app.hook.stream(ctx, env, lambda: None)]
        assert chunks[-1].payload["content"] == "waiting"
    assert len(calls) == bridge.MAX_TOOL_ROUNDS
    assert all(r == {"tasks": []} for r in replies[:-1])
    assert replies[-1] == {"error": {"reason": "not_permitted", "retryable": False}}
    assert grants[-3:-1] == [[], []] and "opa_task" in grants[-1]
    assert "opa_task" in ctx.options["tools"]
    assert not app.store.one("SELECT 1 FROM calls WHERE state!='consumed'")


async def test_secretary_forwards_are_confirmed_and_committed_one_at_a_time(app):
    targets = [dict(TARGET, profile_id=IDS[LOAN]), TARGET]
    ctx = secretary(app, policy=dict(forward=dict(max_children=2, targets=[dict(LEGACY_TARGET, cardName=LOAN), LEGACY_TARGET])))
    rid = uuid4().hex
    batch = {point("opa_send", k): dict(t, parts=k) for k, t in zip(("first", "second"), targets)}
    proofs = {p: await proof(app, ctx, rid, p, args) for p, args in batch.items()}
    task = asyncio.create_task(app.hook._batch(ctx, rid, batch, lambda: None, proofs, None))
    for index, decision in enumerate(("decline", "approve")):
        item = await pending(app)
        await asyncio.sleep(0)
        assert len(app.service.inbox) == index + 1 and not app.service.sent
        args = list(batch.values())[index]
        assert item["type"] == "confirm"
        assert args["profile_id"] in item["content"] and args["parts"] in item["content"]
        result = await app.test_owner.rpc("action", interaction_id=item["interaction_id"], decision=decision)
        assert result["ok"]
    first, second = await asyncio.wait_for(task, 2)
    assert payload(first[1])["error"]["reason"] == "owner_declined"
    assert payload(second[1])["status"] == "needs_input"
    assert [req.arguments for req in app.service.sent] == [list(batch.values())[1]]
