"""Client integration tests at the Core dispatch boundary."""
import asyncio
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings
import pytest_asyncio
from jsonschema import Draft202012Validator
from opa_service import Context, OutcomeUnknown
from opa_service.core.protocol import SCHEMA

from core_peer import A, B, RECORDS, make_service
from fixture_service import LOAN, QUESTIONS, TEST, c, now, settings, synthetic
from phase2_peer import Owner
from test_collaboration import Transport
from test_phase2 import call, pending
from opa_gateway_plugins.collaboration import continuation, session_runtime
from opa_gateway_plugins.collaboration.bridge import Execution
from opa_gateway_plugins.collaboration.core_adapter import CoreAdapter, PARAMS
from opa_gateway_plugins.collaboration.core_adapter.directory import Directory, is_caller
from opa_gateway_plugins.collaboration.core_adapter.host import Turn
from opa_tool_common.collaboration.extended import schema
from opa_gateway_plugins.collaboration.contracts import VerifiedTaskPage, WebContext
from opa_gateway_plugins.collaboration.extended.actions import scope_for
from opa_gateway_plugins.native_gateway.runtime import OPARuntime
from opa_gateway_plugins.native_gateway.personal import account_policy


@pytest_asyncio.fixture
async def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("OPA_BINDING_DIR", str(tmp_path/"grants"))
    monkeypatch.setenv("OPA_BINDING_KEY", uuid4().hex)
    async with AsyncExitStack() as stack:
        peers = []
        for r in RECORDS:
            opts = settings(tmp_path, r["username"], r["agent"])
            opts.update(policy_file=str(Path(__file__).resolve().parents[2]/"tests/collaboration/fixtures/secretary-phase2.yaml"))
            app = OPARuntime(opts, make_service, synthetic)
            await app.configure(enqueue_message=None)
            app.bind_client(Transport())
            await app.start()
            stack.push_async_callback(app.close)
            web = app.test_owner = Owner(r["username"])
            app.register_web(web)
            await web.login()
            assert app.connection.active
            peers.append(app)
        yield peers


def owner(app):
    active = app.connection.active
    options = scope_for(app.policies._read(), owner_agent=active.principal.agent)
    return Execution(active, "chat", "identity", time.time()+60, options=options)


def send(text=QUESTIONS[0]):
    return dict(to=B, profile_id="reg_01", parts=text, allow_forward=False)


def approval_transport(b, *, fail_on_resume=None):
    """Use the actual Core and approval path. Only the host stream is a fixture."""
    original = b.client.send_sourced_stream
    b.client.hook = b.hook
    # The fixture policy soft-denies this term, so a real Web decision is required.
    b.client.attempt = ("opa_reply", dict(type="ask", content="工资咨询，周三有空。请发具体方案。"))

    async def stream(env):
        if fail_on_resume and env.params.get("answers"):
            await fail_on_resume.wait()
            raise PermissionError("fixture lost original call")
        async for obj in original(env):
            obj.payload.payload["usage"] = {"total_tokens": 1}
            yield obj
    b.client.send_sourced_stream = stream


@pytest.mark.asyncio
@pytest.mark.parametrize("delay_before_queue", [False, True])
async def test_accepted_request_outlives_envelope_but_keeps_approval(pair, monkeypatch, delay_before_queue):
    a, b = pair
    approval_transport(b)
    # Move the Client's clock across the message TTL without sleeping or modifying signed data.
    clock = SimpleNamespace(time=time.time)
    monkeypatch.setattr(session_runtime, "time", clock)
    if delay_before_queue:
        clock.time = lambda: time.time()+301
    work = asyncio.create_task(call(a, owner(a), "opa_send", send()))
    item = await pending(b)
    assert item["type"] == "confirm"
    clock.time = lambda: time.time()+301
    key = item["interaction_id"]
    assert (await b.test_owner.rpc("action", interaction_id=key, decision="approve"))["ok"]
    reply = await asyncio.wait_for(work, 3)
    assert reply["status"] == "needs_input"
    assert not (await b.test_owner.rpc("action", interaction_id=key, decision="approve"))["ok"]
    async with asyncio.timeout(2):
        while b.service.host.turns:
            await asyncio.sleep(.01)
    assert (await b.test_owner.rpc("status", interaction_id=key))["payload"]["state"] == "consumed"
    assert b.store.one("SELECT state FROM turns")[0] == "ended"


async def expire_owner_wait(a, b):
    approval_transport(b)
    work = asyncio.create_task(call(a, owner(a), "opa_send", send()))
    key = (await pending(b))["interaction_id"]
    core = b.service.core
    item = core.db.get("pending", key)
    # Advance only this deadline. Core must cancel the worker and commit its own timeout.
    with core.db.transaction():
        core.db.put("pending", key, dict(item, expires=core.clock() - 1))
    await core._expire(B)
    async with asyncio.timeout(3):
        while b.service.host.turns:
            await asyncio.sleep(.01)
        assert (await work)["status"] == "failed"
    assert core.db.get("pending", key)["state"] == "expired"
    assert not (await b.test_owner.rpc("action", interaction_id=key, decision="approve"))["ok"]
    return item


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_expired_wait_releases_only_that_turn(pair, monkeypatch, restart):
    a, b = pair
    original = b.client.send_request
    if restart:
        async def unavailable(env, **kwargs):
            if env.method == "chat.interrupt":
                return SimpleNamespace(ok=True, payload={"success": False})
            return await original(env, **kwargs)
        monkeypatch.setattr(b.client, "send_request", unavailable)
    item = await expire_owner_wait(a, b)
    row = b.store.one("SELECT * FROM turns")
    if restart:
        assert row["state"] == "unknown"
        b.sessions.loaded.clear()
        monkeypatch.setattr(b.client, "send_request", original)
    else:
        assert row["state"] == "failed"
    b.client.attempt = ("opa_reply", dict(type="final", content="2"))
    work = asyncio.create_task(call(a, owner(a), "opa_send", send("请回复数字2")))
    fresh = await pending(b)
    assert fresh["interaction_id"] != item["interaction_id"] and "2" in fresh["content"]
    assert (await b.test_owner.rpc("action", interaction_id=fresh["interaction_id"], decision="approve"))["ok"]
    reply = await asyncio.wait_for(work, 3)
    assert reply["status"] == "replied" and reply["task"] != item["task"]
    assert b.store.one("SELECT state FROM turns WHERE message=?", item["request_id"])[0] == "failed"
    assert b.store.one("SELECT COUNT(DISTINCT sid) FROM turns")[0] == 1
    assert [r.session_id for r in b.client.requests if r.method == "chat.interrupt"] == [row["sid"]]
    methods = [r.method for r in b.client.requests]
    stop = methods.index("chat.interrupt")
    assert methods[stop + 1:stop + 3] == ["session.switch", "chat.send"]
    assert all(r.session_id == row["sid"] for r in b.client.requests[stop:])
    events = b.service.core.db.get("in", item["task"])["events"]
    assert len(events) == 1 and events[0]["reason_code"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "decided", "other_session", "other_result", "no_ack", "lost_ack"])
async def test_unproven_wait_never_unlocks_or_replays(pair, monkeypatch, case):
    a, b = pair
    db = b.service.core.db
    original = b.client.send_request
    stops = []

    async def no_ack(env, **kwargs):
        if env.method == "chat.interrupt":
            stops.append(env.session_id)
            if case == "lost_ack":
                raise TimeoutError()
            return SimpleNamespace(ok=True, payload={"success": False})
        return await original(env, **kwargs)

    monkeypatch.setattr(b.client, "send_request", no_ack)
    item = await expire_owner_wait(a, b)
    row = b.store.one("SELECT * FROM turns")
    assert row["state"] == "unknown" and stops == [row["sid"]]
    key = item["interaction_id"]
    with db.transaction():
        if case == "missing":
            db.delete("pending", key)
        elif case == "decided":
            db.put("pending", key, dict(item, state="decided", result={"approved": True}))
        elif case == "other_session":
            db.put("pending", key, dict(item, state="expired", session="different"))
        elif case == "other_result":
            task = db.get("in", item["task"])
            task["events"][-1]["reason_code"] = "unable"
            db.put("in", item["task"], task)
    bad_transport = case in ("no_ack", "lost_ack")
    if not bad_transport:
        monkeypatch.setattr(b.client, "send_request", original)
    reply = await asyncio.wait_for(call(a, owner(a), "opa_send", send("新委托")), 3)
    assert reply["status"] == "failed"
    assert len(stops) == (2 if bad_transport else 1)
    assert not any(r.method == "chat.interrupt" for r in b.client.requests)
    assert b.store.one("SELECT COUNT(*) FROM turns")[0] == 1
    assert b.store.one("SELECT state FROM turns")[0] == "unknown"


@pytest.mark.asyncio
async def test_lost_approval_wait_is_notice_not_an_action(pair, monkeypatch):
    a, b = pair
    lost = asyncio.Event()
    approval_transport(b, fail_on_resume=lost)
    monkeypatch.setattr(continuation, "SHORT_WAIT", .05)
    a.service.core.wait = .25
    work = asyncio.create_task(call(a, owner(a), "opa_send", send()))
    item = await pending(b)
    lost.set()
    async with asyncio.timeout(2):
        while b.service.host.turns:
            await asyncio.sleep(.01)
    assert b.store.one("SELECT state FROM turns")[0] == "failed"
    key = item["interaction_id"]
    notice, = (await b.test_owner.rpc("snapshot"))["payload"]["items"]
    assert notice["type"] == "notice" and "未执行" in notice["content"]
    assert "工资" not in notice["content"]
    assert not (await b.test_owner.rpc("action", interaction_id=key, decision="approve"))["ok"]
    assert b.service.core.db.get("pending", key)["state"] == "pending"
    assert (await asyncio.wait_for(work, 2))["status"] == "pending"

    # A decision could already have reached Core before the host failure was observed.
    web = Context("web", B, "test", role="owner")
    result = await b.service.core.dispatch(dict(type="decision", arguments=dict(
        interaction_id=key, decision="approve")), web)
    assert result["ok"]
    record = b.service.core.db.get("pending", key)
    assert record["delivery"] == "queued" and not record.get("consumed_by")
    assert (await b.test_owner.rpc("status", interaction_id=key))["payload"]["state"] == "failed"
    req = b.service.core.db.get("in", record["task"])["request"]
    ctx = Context("e2a", B, session=record["session"], task=record["task"], request_id=record["request_id"])
    assert await b.service.host.recover(ctx, req, dict(interaction=key)) == "unavailable"

    async def unknown(*args, **kwargs):
        return "unknown"
    monkeypatch.setattr(b.service.host.sessions, "inspect_turn", unknown)
    assert (await b.test_owner.rpc("status", interaction_id=key))["payload"]["state"] == "unknown"
    assert await b.service.host.recover(ctx, req, dict(interaction=key)) == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("owner_only", [False, True], ids=["scoped", "owner-only"])
async def test_two_real_services(pair, late, owner_only, tmp_path):
    a, b = pair
    if owner_only:
        # Use the personal Web default when the owner did not upload a policy.
        a.policies.path, refs, grants = account_policy({}, A, a.connection.active.principal.user_revision, tmp_path)
        assert not refs and not grants
    who = owner(a)
    if owner_only:
        assert "send_scopes" not in who.options
        assert "error" in await call(a, who, "opa_send", dict(send(), allow_forward=True))
    result = await call(a, who, "opa_find", {"exact_match": "hdsunlan"})
    assert [(c["agent_id"], c["profile_id"]) for c in result["cards"]] == [(B, "reg_01"), (B, "reg_02")]
    assert all(c["name"] == "hdsunlan" for c in result["cards"])
    assert "route" not in str(result) and "cardName" not in str(result)
    # Supply a signed review as the Agent plugin would on a sourced ClientTool request.
    drafts = []
    original = b.client.send_sourced_stream
    release = asyncio.Event()
    if late:
        a.service.core.wait = 0.25
    else:
        release.set()

    async def respond(env):
        await release.wait()
        async for obj in original(env):
            msg = obj.payload.payload
            msg["usage"] = {"total_tokens": 4}
            if msg["event_type"] == "chat.client_tool_request":
                args = msg["arguments"]
                binding = WorkerBindings().read(env.session_id, env.request_id)
                from opa_tool.collaboration.extended.review import assess

                async def allow(payload, policy):
                    pytest.fail("unexpected model disclosure review")
                decision = await assess("opa_reply", args, binding, allow, tool_call_id=msg["request_id"])
                assert decision["action"] == "confirm"
                drafts.append((args, binding))
                decision["tag"] = b.bindings.review_tag(env.session_id, decision["fingerprint"], decision["action"])
                msg["client_tool"] = {"opa_review": decision}
            yield obj
    b.client.send_sourced_stream = respond
    b.client.attempt = ("opa_reply", dict(type="ask", content="哪天方便？", missing=[dict(path="day", required=True)]))
    async def approve_draft():
        item = await pending(b)
        assert item["type"] == "confirm"
        assert (await b.test_owner.rpc("action", interaction_id=item["interaction_id"], decision="approve"))["ok"]

    selected = result["cards"][0]
    request = dict(to=selected["agent_id"], profile_id=selected["profile_id"],
                   parts="请问信贷咨询什么时候有空？", allow_forward=False)
    initial = asyncio.create_task(call(a, who, "opa_send", request))
    if not late:
        await approve_draft()
    question = await asyncio.wait_for(initial, 4)
    if late:
        assert question["status"] == "pending"
        a.service.core.wait = 27
        release.set()
        await approve_draft()
    else:
        assert question["status"] == "needs_input", question
    async with asyncio.timeout(3):
        while not drafts or b.service.host.turns:
            await asyncio.sleep(0.01)
    if late:
        task = question["task"]
        limits = a.hook.actions.limits
        other = replace(who, sid="different-chat")
        assert (await call(a, other, "opa_task", dict(task=task)))["state"] == "input_required"
        assert not limits.continuations(other)
        assert not limits.continuations(who)
        # A list or an empty trailing page does not substitute for the last update.
        await call(a, who, "opa_task", {})
        await call(a, who, "opa_task", dict(task=task, cursor=1))
        assert "followup" not in limits.continuations(who)[task]
        detail = await call(a, who, "opa_task", dict(task=task))
        assert "request_text" not in detail
        evidence = limits.continuations(who)[task]["followup"]["evidence"]
        assert evidence == dict(request=["请问信贷咨询什么时候有空？"],
                                question="<opa-external>哪天方便？</opa-external>",
                                missing=[dict(path="day", required=True)])
        # The model-facing projection cannot be replayed as the original raw update.
        ctx = Context("e2a", A, who.connection.source.connection_id, who.sid, "owner", "read")
        assert not isinstance(a.service._task_page(ctx, dict(task=task), detail), VerifiedTaskPage)
        raw = (await a.service.dispatch(c.ToolRequest(tool_name="opa_task", arguments=dict(task=task)),
                                        replace(tool_context(a), session_id=who.sid))).payload
        for change in (dict(conversation_state="closed"), dict(more=True), dict(next_cursor=2)):
            assert not isinstance(a.service._task_page(ctx, dict(task=task), dict(raw, **change)), VerifiedTaskPage)
        for change in (dict(reply_to="msg_other"), dict(id="msg_other"), dict(kind="reply"),
                       dict(parts=[dict(type="text", text="不同的补问")])):
            changed = deepcopy(raw)
            changed["messages"][-1]["message"].update(change)
            assert not isinstance(a.service._task_page(ctx, dict(task=task), changed), VerifiedTaskPage)
    continuation = dict(to=B, task=question["task"], parts=QUESTIONS[2])
    b.client.attempt = None
    assert "followup" in a.hook.actions.limits.continuations(who)[question["task"]]
    assert "error" in await call(a, replace(who, sid="different-chat"), "opa_send", continuation)
    for override in [dict(profile_id="reg_02"), dict(to=A), dict(allow_forward=False)]:
        assert "error" in await call(a, who, "opa_send", dict(continuation, **override))
    if not owner_only:
        assert "error" in await call(a, who, "opa_send", dict(continuation, parts="工资明细"))
    follow_up = asyncio.create_task(call(a, who, "opa_send", continuation))
    await approve_draft()
    answer = await asyncio.wait_for(follow_up, 4)
    assert answer.get("task") == question["task"], answer
    assert answer["status"] == "replied", answer
    assert "error" in await call(a, who, "opa_send", continuation)
    assert answer["to"] == B and answer["profile_id"] == "reg_01"
    assert [p["type"] for p, _ in drafts] == ["ask", "final"]
    assert all(policy["trusted_user_turns"] and policy["reply_scopes"] for _, policy in drafts)
    evidence = drafts[-1][1]["reply_context"]
    assert evidence["complete"] and evidence["turn"]["task"] == question["task"]
    assert evidence["history"] == [
        dict(request=["请问信贷咨询什么时候有空？"]),
        dict(question=["哪天方便？"], missing=[dict(path="day", required=True)]),
        dict(request=[QUESTIONS[2]]),
    ]
    task = answer["task"]
    assert (await call(a, who, "opa_task", {}))["tasks"][0]["profile_id"] == "reg_01"
    details = await call(a, who, "opa_task", {"task": task, "cursor": 0})
    assert details["terminal"] and details["task"] == task
    assert (await call(a, who, "opa_close", dict(to=B, profile_id="reg_01")))["closed"]
    assert b.store.one("SELECT state FROM sessions")[0] == "closed"
    assert b.store.one("SELECT COUNT(*) FROM core_sessions")[0] == 1


def tool_context(app, ref=None):
    return c.ToolContext(connection=app.connection.active, session_id="work-123",
                         role="secretary" if ref else "owner", call_id="call1", turn=ref,
                         envelope_request_id="env1", request_id="native-request", interrupt_id="interrupt1")


@pytest.mark.asyncio
async def test_binding_order_and_expiry(pair):
    a, _ = pair
    service = a.service
    old = a.connection.active
    a.client.opa_connection = (a.client.target, "conn2")
    await a.connection.sync()
    current = a.connection.active
    assert current.source.generation > old.source.generation
    for event in ("disconnected", "ready"):
        state = await service.dispatch(c.ConnectionEvent(event=event),
            c.ConnectionContext(binding_ref=old.binding_ref, source=old.source))
        assert state.status == "stale" and state.active == (current,)
    assert service.core.bindings[A] == "conn2"
    with pytest.raises(PermissionError):
        await service.dispatch(c.ToolRequest(tool_name="opa_task", arguments={}),
                               replace(tool_context(a), connection=old))
    service.login = a.connection.session = replace(service.login, session_expires_at=now()-timedelta(seconds=1))
    await a.connection.sync()
    assert a.connection.state == "closed"
    await a.test_owner.login()
    assert a.connection.active.binding_ref != current.binding_ref


@pytest.mark.asyncio
async def test_unknown_call_and_conflict_do_not_retry(pair, monkeypatch):
    a, _ = pair
    received = []

    async def submit(req, ctx):
        received.append((req, ctx))
        if len(received) == 1:
            raise OutcomeUnknown(dict(task="tsk_1", id="msg_1"))
        raise ValueError("call already waiting")

    monkeypatch.setattr(a.service.core, "dispatch", submit)
    tc = tool_context(a)
    req = c.ToolRequest(tool_name="opa_send", arguments=send())
    result = await a.service.dispatch(req, tc)
    assert result.payload == dict(status="failed", error=dict(reason="outcome_unknown", retryable=False))
    assert len(received) == 1
    event, ctx = received[0]
    assert ctx == Context("e2a", A, tc.connection.source.connection_id, tc.session_id, "owner", tc.call_id)
    assert event["arguments"] == dict(to=B, profile_id="reg_01", parts=QUESTIONS[0], allow_forward=False)
    with pytest.raises(c.ContractError, match="call_conflict"):
        await a.service.dispatch(req, tc)
    for value in (dict(to=B, profile_id="reg_01", parts="text"), dict(send(), allow_forward=True)):
        with pytest.raises(PermissionError):
            await a.service.dispatch(c.ToolRequest(tool_name="opa_send", arguments=value), tc)
    with pytest.raises(PermissionError):
        await a.service.dispatch({"type": "approval"}, tc)
    assert len(received) == 2


@pytest.mark.asyncio
async def test_preserves_core_claim_and_original_request(pair, monkeypatch):
    _, b = pair
    active = b.connection.active
    ref = c.TurnRef(turn_id="turn1", conversation_id="cnv_1", card_name=LOAN, task="tsk_1",
                    message_id="msg_1", origin="owner")
    tc = tool_context(b, ref)
    original = Context("e2a", B, active.source.connection_id, "logical", "secretary", task=ref.task,
                       request_id=ref.message_id, claim="claim", targets=(A,), profile_id="reg_01",
                       checkpoint={"cursor": 3})
    host = b.service.host
    host.turns[tc.session_id] = Turn(original, ref, active, {"agent": A}, True)
    received = []

    async def submit(req, ctx):
        received.append((req, ctx))
        if req["type"] == "tool":
            assert host.authorize(ctx, A, "ok") == "confirm"
            assert not host.authorize(ctx, A, "changed")
            assert not host.authorize(ctx, B, "ok")
            return dict(receipt="accepted", task_state="completed")
        return dict(interaction_id="cfm_1", approved=True, note="")

    monkeypatch.setattr(b.service.core, "dispatch", submit)
    request = dict(type="approval", content="check", native=dict(request_id=tc.request_id,
                   interrupt_id=tc.interrupt_id, questions=[{"card_id": "card1"}], scope_key="permission_key"))
    assert (await b.service.dispatch(request, tc))["approved"]
    assert received[0] == (request, replace(original,
        call=json.dumps(["permission", tc.request_id, tc.interrupt_id])))
    reply = c.ToolRequest(tool_name="opa_reply", arguments=dict(content="ok"))
    await b.service.dispatch(reply, tc)
    assert received[1][1] == replace(original, call=tc.call_id)
    assert not host.authorize(received[1][1], A, "ok")
    with pytest.raises(PermissionError):
        await b.service.dispatch(request, replace(tc, request_id="wrong"))
    with pytest.raises(PermissionError):
        await b.service.dispatch(reply, replace(tc, turn=replace(ref, task="tsk_wrong")))
    with pytest.raises(PermissionError):
        await b.service.dispatch(c.ToolRequest(tool_name="opa_close",
                                 arguments=dict(to=B, profile_id="reg_01")), tc)
    with pytest.raises(PermissionError):
        await b.service.dispatch(c.ToolRequest(tool_name="opa_notify", arguments=dict(
            type="confirm", content="check", outbound=dict(to=B, profile_id="reg_01", parts="ok"))), tc)
    with pytest.raises(PermissionError):
        await b.service.dispatch(c.ToolRequest(tool_name="opa_task", arguments={}), tool_context(b))
    assert len(received) == 2


@pytest.mark.asyncio
async def test_web_identity_and_pagination(pair, monkeypatch):
    a, b = pair
    calls = []

    async def events(req, ctx):
        calls.append((req, ctx))
        if req["type"] == "tool":
            return {"cards": [dict(agent_id=B, name="hdsunlan", profile_id="reg_02")], "next_cursor": "c2"}
        return [dict(profile_id="reg_01", agent=B, type="native", interaction_id="cfm_1",
                     content="approve", expires=time.time()+10, native={"scope_key": "scope"})]

    monkeypatch.setattr(b.service.core, "dispatch", events)
    web = WebContext(connection=b.connection.active, web_connection_id=7)
    snapshot = await b.service.dispatch(dict(type="snapshot", arguments={}), web)
    assert calls[0][1] == Context("web", B, "7", role="owner")
    assert snapshot["items"][0]["cardName"] == LOAN
    assert snapshot["items"][0]["expires"] > time.time()
    with pytest.raises(PermissionError):
        await b.service.dispatch(dict(type="snapshot", arguments={"agent": A}), web)
    with pytest.raises(PermissionError):
        await b.service.dispatch(dict(type="snapshot", arguments={}), replace(web, connection=a.connection.active))
    page = await b.service.dispatch(c.ToolRequest(tool_name="opa_find",
        arguments={"intent": "test", "cursor": "c1"}), tool_context(b))
    assert calls[1][0]["arguments"]["cursor"] == "c1"
    assert page.payload["next_cursor"] == "c2" and page.payload["cards"][0]["profile_id"] == "reg_02"


def test_no_guessed_routes_and_no_unsupported_budgets(tmp_path):
    cfg = settings(tmp_path, "hdlinyue", "linyue-work")["service_config"]
    directory = Directory(cfg, RECORDS)
    with pytest.raises(PermissionError):
        directory.result("opa_find", [dict(agent_id=B, name=LOAN, profile_id="reg_unknown")])
    with pytest.raises(PermissionError):
        directory.route(dict(to=B, profile_id="unknown"))
    rows = deepcopy(RECORDS)
    rows[1]["cards"][1]["profile_id"] = "reg_01"
    with pytest.raises(ValueError):
        Directory(cfg, rows)
    for key in ("tokens", "daily_tokens"):
        with pytest.raises(ValueError, match="trusted usage"):
            CoreAdapter(config=cfg, agent="linyue-work", session_runtime=None, records=RECORDS, login_proof=None,
                        deployment=dict(organization="bank.example", agents={A: {}}, limits={key: 100}))


@pytest.mark.parametrize("target", [
    dict(to="sunlan-work", profile_id="reg_01"),
    dict(to=B, cardName=LOAN),
    dict(to=B, cardName="信贷咨询", profile_id="reg_01"),
    dict(to=B, display_name="信贷咨询"),
    dict(to=B, profile_id="信贷咨询"),
    dict(to=B),
])
def test_only_complete_profile_address_can_start_or_close(target):
    with pytest.raises(ValueError):
        schema.check("opa_send", dict(target, parts="hello"))
    with pytest.raises(ValueError):
        schema.check("opa_close", target)


def test_forward_to_second_profile_is_not_a_reply_to_the_caller():
    sender = dict(agent=B, profile_id="reg_01")
    assert is_caller(dict(to=B, profile_id="reg_01"), sender)
    assert not is_caller(dict(to=B, profile_id="reg_02"), sender)
    assert not is_caller(dict(to=B), sender)


def test_different_profile_in_response_is_not_a_receipt():
    reply = dict(to=B, profile_id="reg_02", task="tsk_a", status="pending", phase="working")
    with pytest.raises(PermissionError, match="result binding mismatch"):
        schema.result("opa_send", send(), reply)


def test_service_request_schemas(tmp_path):
    """Validate the Client requests against the installed or supplied Service schema."""
    cfg = settings(tmp_path, "hdlinyue", "linyue-work")["service_config"]
    directory = Directory(cfg, RECORDS)
    path = os.environ.get("OPA_CORE_CONTRACTS")
    contract = json.loads(Path(path).read_bytes()) if path else SCHEMA
    Draft202012Validator.check_schema(contract)
    if path:
        assert set(PARAMS.values()) <= contract["$defs"].keys()

    def valid(key, data):
        if key in contract["$defs"]:
            Draft202012Validator({**contract, "$ref": "#/$defs/" + key}).validate(data)

    queries = [
        ("opa_find", dict(intent="test", exact_match="tester", limit=50, cursor="c1")),
        ("opa_send", send()),
        ("opa_send", dict(to=B, profile_id="reg_01", parts="retry", task="tsk_a")),
        ("opa_reply", dict(type="ask", content="question")),
        ("opa_task", dict(task="tsk_a", cursor=0)),
        ("opa_close", dict(to=B, profile_id="reg_02")),
        ("opa_notify", dict(type="confirm", content="ask", outbound=dict(to=B, profile_id="reg_01",
                                                                          parts="text"))),
    ]
    for tool, args in queries:
        schema.check(tool, args)
        converted = directory.arguments(tool, args)
        valid(PARAMS[tool], converted)
        assert "cardName" not in str(converted)
    valid("OwnerActionParams", dict(interaction_id="cfm_a", decision="approve", scope="session"))
    for sender in (dict(agent=A), dict(agent=B, profile_id="reg_02")):
        outbound = dict(to=sender["agent"], parts="text")
        if "profile_id" in sender:
            outbound["profile_id"] = "reg_02"
        args = dict(type="confirm", content="approve", outbound=outbound)
        converted = directory.arguments("opa_notify", args, sender)
        valid("NotifyToolParams", converted)
        assert converted["outbound"]["parts"] == [{"type": "text", "text": "text"}]
        assert converted["outbound"].get("profile_id") == sender.get("profile_id")
        assert converted["outbound"]["to"] == sender["agent"]


@pytest.mark.asyncio
async def test_identity_must_have_current_revision_and_expiry(pair):
    a, _ = pair
    svc = a.service
    verified = a.connection.active.principal
    svc.login = replace(svc.login, session_expires_at=now()-timedelta(seconds=1))
    request = c.LoginRequest(username=verified.username, password="test-only", agents=(verified.agent,))
    context = c.LoginContext(web_connection_id="test", login_attempt_id="login2")
    for principal, expiry in ((replace(verified, user_revision=""), now()+timedelta(hours=1)),
                              (verified, now()-timedelta(seconds=1)),
                              (replace(verified, username="other"), now()+timedelta(hours=1))):
        svc.login_proof = lambda identity: (principal, expiry)
        with pytest.raises(c.ContractError, match="identity_unresolved"):
            await svc.dispatch(request, context)
        assert not svc.active and not svc.login


def test_no_optional_reporting(tmp_path):
    opts = settings(tmp_path, "hdlinyue", "linyue-work")
    with pytest.raises(ValueError, match="usage/delivery"):
        OPARuntime(dict(opts, dispatch_reports=["usage"]), make_service, synthetic)


@pytest.mark.asyncio
async def test_repeated_digit_replies_use_real_core_receipts(pair):
    """Exercise two real Core ledgers. Only the host stream, transport and Web owner are fixtures."""
    a, b = pair
    approval_transport(b)
    who = owner(a)
    receipts, tasks = set(), set()
    for text in ["1", "2", "工资明细", "周三上午有空。"] * 3:
        b.client.attempt = ("opa_reply", dict(type="final", content=text))
        request = "请回复数字" + text if text.isdigit() else "请回复查询结果。"
        work = asyncio.create_task(call(a, who, "opa_send", send(request)))
        item = await pending(b)
        key = item["interaction_id"]
        assert item["type"] == "confirm" and text in item["content"] and key not in receipts
        view = item["preview"]
        assert view["sender"] == view["recipient"] == {"address": "linyue-work/jiuwen@bank.example"}
        assert view["title"] == "确认外发 · 正式回复" and not view["note"]
        assert view["history"] == [dict(kind="request", texts=[request])] and view["complete"]
        assert view["parts"] == [dict(type="text", text=text)]
        assert all(marker not in item["content"] for marker in ('"sender":', '"type": "text"', "null"))
        assert not work.done()
        assert (await b.test_owner.rpc("action", interaction_id=key, decision="approve"))["ok"]
        reply = await asyncio.wait_for(work, 4)
        assert reply["status"] == "replied" and reply["task"] not in tasks
        assert reply["reply"]["parts"] == [dict(type="text", text=f"<opa-external>{text}</opa-external>")]
        async with asyncio.timeout(3):
            while b.service.host.turns:
                await asyncio.sleep(.01)
        assert (await b.test_owner.rpc("status", interaction_id=key))["payload"]["state"] == "consumed"
        assert not b.hook.actions.approvals.previews
        assert not (await b.test_owner.rpc("action", interaction_id=key, decision="approve"))["ok"]
        receipts.add(key)
        tasks.add(reply["task"])
    assert len(receipts) == len(tasks) == 12
    assert b.store.one("SELECT COUNT(DISTINCT sid) FROM core_sessions")[0] == 1


@pytest.mark.asyncio
async def test_verified_child_result_continues_only_the_parent_turn(pair, monkeypatch):
    a, b = pair
    approval_transport(b)
    host, core = b.service.host, b.service.core
    pending_send = asyncio.create_task(call(a, owner(a), "opa_send", send()))
    item = await pending(b)
    parent, = host.turns.values()
    ctx = parent.original
    assert (await b.test_owner.rpc("action", interaction_id=item["interaction_id"], decision="approve"))["ok"]
    await asyncio.wait_for(pending_send, 3)
    async with asyncio.timeout(2):
        while host.turns:
            await asyncio.sleep(.01)
    task = core.db.get("in", ctx.task)
    turn = core.db.get("turn", [ctx.task, ctx.request_id])
    event = dict(id="msg_child", kind="reply", task="tsk_child", parts=[dict(type="text", text="已核对")])
    child = dict(parent=ctx.task, request_id=ctx.request_id, task=event["task"], cid=task["cid"],
                 state="dispatching", event=event)
    # Model the ledger immediately after Core has claimed a parked task.
    with core.db.transaction():
        core.db.put("in", ctx.task, dict(task, state="working"))
        core.db.put("turn", [ctx.task, ctx.request_id], dict(turn, status="running", claim="resume",
                    child_event=event["id"], generation=core.generations[ctx.agent]))
        core.db.put("child", event["id"], child)
    ctx = replace(ctx, claim="resume")
    seen = []

    async def stream(execution, env, verify):
        verify()
        seen.append((execution.turn, env.params["query"]))
        yield "ok"
    monkeypatch.setattr(b.hook, "stream", stream)
    for bad_ctx, bad_event in ((ctx, dict(event, parts=[])), (replace(ctx, claim="old"), event)):
        with pytest.raises(PermissionError):
            await host.followup(bad_ctx, bad_event)
    await host.followup(ctx, event)
    with pytest.raises(PermissionError):
        await host.followup(ctx, event)
    (ref, query), = seen
    assert ref.message_id == ctx.request_id and ref.task == ctx.task and ref.turn_id != parent.ref.turn_id
    assert "已核对" in query and QUESTIONS[0] not in query
    assert b.store.one("SELECT COUNT(DISTINCT sid) FROM turns")[0] == 1
    assert await host.recover(ctx, task["request"], {"child_event": event["id"]}) == "unknown"
