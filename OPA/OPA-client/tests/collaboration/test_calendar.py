"""Local capability tests only. Live scheduling and routing are left to the model."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings

from opa_gateway_plugins.collaboration.bridge import Execution, OwnerQuestion, envelope
from opa_gateway_plugins import workspace as ws
from opa_gateway_plugins.calendars import calendar_for
from opa_tool_common.collaboration import resource_call as calls
from opa_tool_common.collaboration.extended import schema
from opa_tool.collaboration.extended import review
from opa_gateway_plugins.collaboration.extended.actions import scope_for
from test_phase2 import app, secretary


EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
FOLDER = EXAMPLES / "meeting/alice/workspace"


@pytest.fixture
def bound(tmp_path, monkeypatch):
    monkeypatch.setenv("OPA_WORKSPACE_HOME", str(tmp_path.resolve() / "private"))

    def register(principal, role="alice", folder=None):
        root = folder or EXAMPLES / "meeting" / role / "workspace"
        ws.publish(principal, root, card="office", visitors=["alex/jiuwen@example.org"],
                   expected=ws.digest(ws.inspect_folder(root)))
        return ws.binding(principal)
    return register


def test_default_off_and_separate_permissions():
    assert not set(scope_for({"calendar_owners": ["alex"]})["tools"]) & {"opa_calendar","workspace_tool"}
    assert "opa_calendar" not in schema.PARAMS


@pytest.mark.parametrize("extra", ["owner", "approval", "path", "task", "source_ref"])
def test_no_model_supplied_authority(extra):
    with pytest.raises(ValueError):
        schema.check("workspace_tool", dict(tool_id="calendar", operation="free", args={}, **{extra: "x"}))


@pytest.fixture
def event():
    return dict(id="meeting-1", title="Team", organizer="alex", participants=["alex", "lee"],
                start="2030-06-03T15:00:00+08:00", end="2030-06-03T15:30:00+08:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "interrupt", "identity", "call"])
async def test_owner_question_root_alias_is_bound_and_single_use(app, change):
    ctx = Execution(app.connection.active, "owner", "id", time.time()+60, options=scope_for({}))
    request = envelope("chat.send", "owner", ctx.sid, query="test")
    roots = []

    async def stream(env):
        rid = env.request_id
        source = NS(target=app.client.target, session_id=ctx.sid, request_id=rid)
        if app.hook.bindings.remote:
            WorkerBindings().receive(ctx.sid, rid, dict(env.params))
        roots.append(WorkerBindings().read(ctx.sid, rid).get("resumed_from"))
        if rid == request.request_id:
            question = dict(event_type="chat.ask_user_question", source="ask_user_interrupt",
                            request_id="call", interrupt_id="card")
            yield NS(source=source, payload=NS(request_id=rid, is_complete=False, payload=question))
        yield NS(source=source, payload=NS(request_id=rid, is_complete=True, payload={"event_type": "chat.final"}))

    app.client.send_sourced_stream = stream
    async for _ in app.hook.stream(ctx, request, lambda: None):
        pass
    if change == "identity":
        ctx = replace(ctx, identity="new")
    for _ in range(2):
        reply = envelope("chat.send", "owner", ctx.sid, source="ask_user_interrupt",
                         request_id="wrong" if change == "call" else "call",
                         interrupt_id="wrong" if change == "interrupt" else "card", answers=[{}])
        async for _ in app.hook.stream(ctx, reply, lambda: None):
            pass
    assert roots == [None, request.request_id if change == "none" else None, None]


def invitations(event):
    return {f"task{i}": dict(to=f"account{i}/{guest}@example.org", profile_id="work", followup={
        "evidence": {"question": calls.receipt("calendar", event, f"task{i}")}})
        for i, guest in enumerate(event["participants"]) if guest != event["organizer"]}


def test_confirmed_guest_is_agent_not_username_or_profile(event):
    rows = invitations(event)
    assert calls.confirmed_targets("calendar", event, rows) == {"lee": calls.receipt("calendar", event, "task1")}
    with pytest.raises(PermissionError, match="unbound confirmation"):
        calls.confirmed_targets("calendar", event, {"task1": dict(rows["task1"], to="lee")})
    rows["task2"] = dict(to=rows["task1"]["to"], profile_id="other", followup={
        "evidence": {"question": calls.receipt("calendar", event, "task2")}})
    with pytest.raises(PermissionError, match="ambiguous confirmation"):
        calls.confirmed_targets("calendar", event, rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [True, False])
async def test_native_booking_interrupt_and_resume(monkeypatch, event, approve, bound):
    from jiuwenswarm.agents.harness.common.rails.ask_user_contract import build_ask_user_interactive_input
    from jiuwenswarm.agents.harness.common.rails.interrupt.interrupt_helpers import (
        convert_interactions_to_ask_user_question,
    )
    from openjiuwen.core.foundation.llm import AssistantMessage
    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
    from openjiuwen.core.runner.callback import AbortError
    from openjiuwen.core.single_agent.interrupt.handler import ToolInterruptHandler
    from openjiuwen.core.single_agent.interrupt.response import ToolCallInterruptRequest
    from openjiuwen.core.single_agent.interrupt.state import (
        RESUME_INTERRUPT_ANSWERS_KEY, ToolInterruptEntry, ToolInterruptionState, issue_interrupt_id,
    )
    from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "worker/tests"))
    from test_role_skills import attach, context

    skills = SkillUseRail(skills_dir=[])
    rail = attach(monkeypatch, skills)
    await skills.reload_skills()
    plan = bound(NS(org="test", username="test", agent="alex", revision="r"))
    rail.initial.update(tools=["workspace_tool"], catalog=ws.catalog(plan, "alex", "owner"),
                        continuations=invitations(event))
    ctx = context()
    ctx.inputs.tool_name = "workspace_tool"
    ctx.inputs.tool_args = dict(tool_id="calendar", operation="book", args=event)
    call = ctx.inputs.tool_call = ToolCall(name="workspace_tool", id="book-call", type="function",
                                         arguments=json.dumps(ctx.inputs.tool_args))
    with pytest.raises(AbortError) as paused:
        await rail.before_tool_call(ctx)
    request = paused.value.cause.request
    issue_interrupt_id(request, call.id, None)
    view = ToolCallInterruptRequest.from_tool_call(request, call)
    card = convert_interactions_to_ask_user_question([dict(id=call.id, value=view)])
    assert card["source"] == "ask_user_interrupt" and card["kind"] == "ask_user"
    assert card["request_id"] == call.id and card["interrupt_id"] == request.interrupt_id
    q, = card["questions"]
    assert event["title"] in q["question"] and not q["multi_select"]
    owner = NS(identity="user", connection="web", deadline=time.time()+600)
    saved = OwnerQuestion.capture(owner, card, "root")
    assert saved.approval_card == q["question"] and saved.expires <= time.time()+120
    choice = q["options"][1 if approve else 0]["label"]
    answers = [dict(question=q["question"], selected_options=[choice])]
    native = build_ask_user_interactive_input(call.id, answers)
    state = ToolInterruptionState(ai_message=AssistantMessage(content="", tool_calls=[call]), iteration=1,
        interrupted_tools={call.id: ToolInterruptEntry(tool_call=call, interrupt_requests={call.id: request})})
    fresh = ToolInterruptHandler._attribute_answers(state, native)
    ctx.extra[RESUME_INTERRUPT_ANSWERS_KEY] = ToolInterruptHandler._call_answers(state, fresh)
    await rail.before_tool_call(ctx)
    assert ctx.extra.get("_skip_tool", False) == (not approve)
    if not approve:
        assert json.loads(ctx.inputs.tool_msg.content) == {"approved": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "call", "custom", "cancel", "meeting", "missing", "expired", "card"])
async def test_gateway_books_only_exact_web_choice_once(app, event, monkeypatch, change, bound):
    user = app.connection.active.principal
    owner = user.agent
    bound(user)
    ctx = Execution(app.connection.active, "owner", "identity", time.time()+60,
                    options=ws.attach(scope_for({}),user))
    event.update(organizer=owner, participants=sorted([owner, "lee", "ann"]))
    args = dict(tool_id="calendar", operation="book", args=event)
    rows = invitations(event)
    monkeypatch.setattr(app.hook.actions.limits, "continuations", lambda ctx: rows)
    cal = app.hook.actions.resources
    with pytest.raises(PermissionError):
        await cal.execute(ctx, "workspace_tool", args, lambda: None, call="book")
    text = calls.offer(ctx.options["catalog"], args, rows)
    question = dict(question=text, multi_select=False, options=calls.OPTIONS)
    payloads = []

    async def stream(env):
        def emit(event_type, **data):
            source = NS(target=app.client.target, session_id=ctx.sid, request_id=env.request_id)
            chunk = NS(request_id=env.request_id, is_complete=False, payload=dict(event_type=event_type, **data))
            return NS(source=source, payload=chunk)

        if "answers" not in env.params:
            yield emit("chat.ask_user_question", source="ask_user_interrupt", request_id="book",
                       interrupt_id="card", kind="ask_user", questions=[question])
        elif env.params["source"] == "ask_user_interrupt":
            yield emit("chat.client_tool_request", source="client_tool_interrupt", request_id="book",
                       tool_call_id="other" if change == "call" else "book", tool_name="workspace_tool",
                       interrupt_id=env.request_id, arguments=args)
        else:
            payloads.append(env.params["answers"][0]["result"])
            yield emit("chat.tool_result", tool_name="workspace_tool",
                       tool_call_id="other" if change == "call" else "book")
        yield emit("chat.final")

    app.client.send_sourced_stream = stream
    request = envelope("chat.send", "owner", ctx.sid, query="test")
    async for _ in app.hook.stream(ctx, request, lambda: None):
        pass
    assert cal.snapshot(ctx.connection) == []
    if change == "meeting":
        event.update(title="New title")
        rows = invitations(event)  # even a new set of valid receipts is insufficient
    if change == "missing":
        rows.popitem()
    if change == "expired":
        app.hook.owner_questions[ctx.sid] = replace(app.hook.owner_questions[ctx.sid], expires=time.time()-1)
    choice = calls.CANCEL if change == "cancel" else calls.APPROVE
    answer = dict(question=text, selected_options=[choice])
    if change == "custom":
        answer.update(selected_options=[], custom_input=calls.APPROVE)
    for _ in range(2):
        reply = envelope("chat.send", "owner", ctx.sid, source="ask_user_interrupt",
                         request_id="book", interrupt_id="wrong" if change == "card" else "card", answers=[answer])
        async for _ in app.hook.stream(ctx, reply, lambda: None):
            pass
    assert [p["is_error"] for p in payloads] == [change != "none", True]
    assert len(await calendar_for(user).month("2030-06")) == int(change == "none")
