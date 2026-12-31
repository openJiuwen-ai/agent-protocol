"""Exercise the installed Hook protocol, including incomplete and replayed E2A checks."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings

from opa_gateway_plugins.collaboration import continuation
from opa_gateway_plugins.collaboration.bindings import Bindings, digest
from opa_gateway_plugins.collaboration.bridge import envelope
from test_collaboration import pair, send
from test_parallel import owner_pair, payload, point, proof, send_result
from test_phase2 import app, permission_event, secretary

pytestmark = pytest.mark.asyncio


async def test_worker_complete_uses_same_call_and_only_returns_final_output(app, tmp_path, monkeypatch):
    from jiuwenswarm.agents.harness.common.rails.permissions.root_context import ROOT_CONTEXT_KEY, RootDecisionContext
    from openjiuwen.core.foundation.tool.client import ClientToolResult
    from openjiuwen.core.single_agent.interrupt import ToolInterruptException
    from opa_tool.jiuwenswarm.collaboration import plugin
    from opa_tool.jiuwenswarm.collaboration.extended import Send

    monkeypatch.setattr(plugin, "WORKER_PAUSE", 0)
    ctx, args, _ = owner_pair(app, tmp_path)
    updates = []

    async def write_stream(frame):
        updates.append(frame)

    rid, call = uuid4().hex, NS(id="call")
    extra = {ROOT_CONTEXT_KEY: RootDecisionContext(ctx.sid, rid, "web", ())}
    cb = NS(inputs=NS(run_context={"extra": extra}))
    context = NS(callback_context=cb, tool_call=call, session=NS(write_stream=write_stream))
    tool = Send()
    ticket = dict(ref="abc", binding=digest("opa_send", call.id, args), request=call.id)
    with app.bindings.activate(ctx, rid, waits={call.id: ticket}):
        invalid = ClientToolResult(content="", data={"opa_wait": "unrelated"})
        assert not (await tool.complete(args, invalid, context)).success
        waiting = ClientToolResult(content="", data={"opa_wait": "abc"})
        with pytest.raises(ToolInterruptException) as paused:
            await tool.complete(args, waiting, context)
        assert paused.value.tool_call is call
        assert paused.value.request.client_request == {"opa_check": "abc"}
        assert len(updates) == 1
    with app.bindings.activate(ctx, rid):
        assert not (await tool.complete(args, waiting, context)).success
        final = await tool.complete(args, ClientToolResult(content="done"), context)
        assert final.success and "done" in str(final.data)


async def test_work_project_is_on_agent_server(pair, monkeypatch):
    owner, receiver = pair
    monkeypatch.setenv("OPA_BINDING_MODE", "e2a")
    owner.hook.bindings = Bindings()
    receiver.hook.bindings = Bindings()
    rpc = receiver.client.send_request
    directory = "/remote/private/OPA-work"

    async def server(env, *, timeout):
        result = await rpc(env, timeout=timeout)
        if env.method == "project.create":
            assert "project_dir" not in env.params
            result.payload["project_dir"] = directory
        if env.method == "session.create":
            assert env.params["cwd"] == env.params["project_dir"] == directory
        return result

    monkeypatch.setattr(receiver.client, "send_request", server)
    await send(owner)
    assert len(receiver.service.sessions) == 1
    assert all(str(receiver.store.root) not in str(req.params) for req in receiver.client.requests)


@pytest.mark.parametrize("attack", [None, "wrong_session", "wrong_request", "tamper", "replay", "other_key"])
async def test_signed_grants(app, monkeypatch, attack):
    monkeypatch.setenv("OPA_BINDING_MODE", "e2a")
    monkeypatch.delenv("OPA_BINDING_DIR")
    binding = Bindings()
    ctx = replace(secretary(app), sid=uuid4().hex)
    params = {"source": "client_tool_interrupt", "answers": [{"request_id": "original"}]}
    rid = uuid4().hex
    with binding.activate(ctx, rid, params=params):
        packet = deepcopy(params)
    assert "opa_grant" not in params
    sid = ctx.sid
    if attack == "wrong_session":
        sid += "different"
    if attack == "wrong_request":
        rid += "different"
    if attack == "tamper":
        packet["answers"][0]["request_id"] = "different"
    if attack == "replay":
        WorkerBindings().receive(sid, rid, deepcopy(packet))
        assert WorkerBindings().read(sid, rid)["task"] == ctx.turn.task
    if attack == "other_key":
        monkeypatch.setenv("OPA_BINDING_KEY", uuid4().hex)
    worker = WorkerBindings()
    worker.receive(sid, rid, packet)
    assert "opa_grant" not in packet
    if attack:
        with pytest.raises(PermissionError):
            worker.read(sid, rid)
        return
    grant = worker.read(sid, rid)
    assert grant["turn_id"] == ctx.turn.turn_id and grant["card_name"] == ctx.turn.card_name
    event = permission_event("call", {"path": "a.txt"})
    record = worker.record_tool(grant, "call", "secretary_read", {"path": "a.txt"})
    assert binding.permission(ctx, rid, event, record)["tool_name"] == "secretary_read"
    with pytest.raises(PermissionError):
        binding.permission(ctx, rid, permission_event("call", {"path": "b.txt"}), record)
    with pytest.raises(PermissionError):
        binding.permission(ctx, rid, event)
    worker.receive(sid, uuid4().hex, {})
    with pytest.raises(PermissionError):
        worker.read(sid, rid)


@pytest.mark.parametrize("case", ["ok", "pending", "swapped", "repeat", "changed", "missing", "expired",
                                  "disconnect", "timeout", "no_check", "reused_ref"])
async def test_split_batch(app, tmp_path, monkeypatch, case):
    ctx, a, b = owner_pair(app, tmp_path)
    batch = {point("opa_send", "a"): a, point("opa_send", "b"): b}
    released, cancelled = asyncio.Event(), asyncio.Event()
    dispatched, tickets, final = [], [], []
    monkeypatch.setattr(continuation, "SHORT_WAIT", 0.025)
    if case == "timeout":
        monkeypatch.setattr(continuation, "SEND_TIMEOUT", 0.12)

    async def dispatch(req, tc):
        dispatched.append(tc.request_id)
        if tc.request_id == "a":
            try:
                await released.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        result = send_result(req, tc)
        if case == "pending" and tc.request_id == "a":
            result.payload.pop("question")
            result.payload.update(status="pending", phase="working")
        return result

    def verify():
        if case == "expired" and tickets:
            raise PermissionError("grant withdrawn")

    async def stream(env):
        def emit(kind, **data):
            src = NS(target=app.client.target, session_id=ctx.sid, request_id=env.request_id)
            chunk = NS(request_id=env.request_id, is_complete=False, payload=dict(event_type=kind, **data))
            return NS(source=src, payload=chunk)
        answers = env.params.get("answers")
        if not answers:
            for p, args in batch.items():
                review = await proof(app, ctx, env.request_id, p, args)
                yield emit("chat.client_tool_request", source="client_tool_interrupt", tool_name=p.name,
                           request_id=p.request_id, interrupt_id=p.interrupt_id, arguments=args,
                           client_tool={"opa_review": review})
        elif "data" in answers[0]["result"]:
            refs = {v["request_id"]: v["result"]["data"]["opa_wait"] for v in answers}
            assert len(set(refs.values())) == 2
            assert not any(set(refs.values()) & set(old.values()) for old in tickets)
            tickets.append(refs)
            assert len(tickets) <= 20
            if case == "disconnect":
                raise ConnectionError("link lost")
            if case in ("ok", "pending") and len(tickets) == 2:
                released.set()
            if case == "reused_ref" and len(tickets) == 2:
                refs = tickets[0]
            for p, args in reversed(batch.items()):
                if case == "missing" and p.request_id == "b":
                    continue
                ref = refs["b"] if case == "swapped" else refs[p.request_id]
                yield emit("chat.client_tool_request", source="client_tool_interrupt", tool_name=p.name,
                           request_id=p.request_id, interrupt_id=p.interrupt_id if case == "repeat" else uuid4().hex,
                           arguments=dict(args, parts="changed") if case == "changed" else args,
                           client_tool={} if case == "no_check" else {"opa_check": ref})
        else:
            for answer in answers:
                assert not answer["interrupt_id"].startswith("interrupt-")
                final.append((answer["request_id"], payload(answer)))
                yield emit("chat.tool_result", tool_name="opa_send", tool_call_id=answer["request_id"])
        yield emit("chat.final", content="end")

    monkeypatch.setattr(app.client, "send_sourced_stream", stream)
    monkeypatch.setattr(app.hook.actions, "dispatch", dispatch)
    env = envelope("chat.send", "hdsunlan", ctx.sid, query="test")
    async def run():
        return [chunk.payload async for chunk in app.hook.stream(ctx, env, verify)]
    if case in ("ok", "pending", "timeout"):
        chunks = await run()
        assert [data["event_type"] for data in chunks] == ["chat.tool_result", "chat.tool_result", "chat.final"]
        assert final[0][0] == "b" and final[0][1]["task"] == "tsk_b"
        if case in ("ok", "pending"):
            assert final[1][1]["task"] == "tsk_a" and len(tickets) == 2
            assert final[1][1]["status"] == ("pending" if case == "pending" else "needs_input")
        else:
            assert final[1][1]["error"] == {"reason": "submission_unknown", "retryable": False}
        assert app.store.one("SELECT COUNT(*) FROM calls WHERE state='consumed'")[0] == 2
    else:
        with pytest.raises((PermissionError, ConnectionError)):
            await run()
        assert not final
    assert cancelled.is_set() == (case not in ("ok", "pending"))
    assert sorted(dispatched) == ["a", "b"]
    assert not app.hook.active
