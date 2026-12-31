"""Component checks: synthetic users, no live account, transport or human interaction."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import shutil
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import yaml

from opa_gateway_plugins import workspace as ws
from opa_gateway_plugins.workspace.actions import Resources, WriteApproval
from opa_gateway_plugins.workspace.runner import run
from opa_gateway_plugins.collaboration.bridge import Execution
from opa_gateway_plugins.collaboration.policy import Policies
from opa_gateway_plugins.calendars import CalendarIdentity, NotConfigured, calendar_for
from opa_tool_common.collaboration.resource_call import offer
from fixture_service import settings
from test_calendar import bound, event, EXAMPLES
from test_phase2 import app

SENDER = "alex/jiuwen@example.org"


def client(bound, tmp, role, account, folder=None):
    user = CalendarIdentity("example.org", account, account, "1")
    bound(user, role, folder)
    connection = NS(principal=user)
    turn = None if role == "alice" else NS(origin="owner", card_name="office", task="tsk_"+account, turn_id="t1")
    opts = ws.attach(dict(tools=[], root=str(tmp/"reception"/account/"private"),
                          resources={}, reply_context=dict(complete=True, history=[])), user, turn, SENDER)
    return Execution(connection, account, "id-"+account, time.time()+80, turn, SENDER, options=opts)


def executor(rows=None):
    return Resources(AsyncMock(), NS(continuations=lambda ctx: rows or {}))


def args(op, value):
    return dict(tool_id="calendar", operation=op, args=value)


async def invoke(res, ctx, op, value):
    return await res.execute(ctx, "workspace_tool", args(op, value), lambda: None, "call")


async def read(res, ctx, key):
    return await res.execute(ctx, "workspace_read", {"resource_id":key}, lambda: None, "call")


async def grant(res, user, event, approve=True):
    work = asyncio.create_task(invoke(res, user, "accept", event))
    async with asyncio.timeout(3):
        while not res.snapshot(user.connection):
            if work.done():
                return await work
            await asyncio.sleep(.005)
    item, = res.snapshot(user.connection)
    assert item["type"] == "resource" and event["title"] in item["content"]
    decision = dict(interaction_id=item["interaction_id"], decision="approve" if approve else "decline")
    with pytest.raises(PermissionError):
        res.decide(NS(), decision)
    res.decide(user.connection, decision)
    with pytest.raises(PermissionError):
        res.decide(user.connection, decision)
    return await work


@pytest.mark.asyncio
@pytest.mark.parametrize("role,account", [("alice", "alex"), ("bob", "lee")])
async def test_calendar_off_blocks_existing_and_new_tool_access(tmp_path, bound, event, monkeypatch, role, account):
    ctx = client(bound, tmp_path.resolve(), role, account)
    principal = ctx.connection.principal
    slot = dict(start=event["start"], end=event["end"], minutes=30)
    assert "calendar" in ctx.options["catalog"]["tools"]
    monkeypatch.setenv("OPA_CALENDAR_PROVIDER", "off")
    with pytest.raises(NotConfigured):
        calendar_for(principal)
    with pytest.raises(PermissionError):
        await invoke(executor(), ctx, "free", slot)
    opts = ws.attach(dict(tools=[], root=ctx.options["root"]), principal, ctx.turn, SENDER)
    assert opts["tools"] == ["workspace_read"]
    assert opts["catalog"]["resources"] and not opts["catalog"]["tools"]
    ctx.options.update(opts)
    assert (await read(executor(), ctx, "catalog"))["resources"]
    with pytest.raises(PermissionError):
        await invoke(executor(), ctx, "free", slot)


@pytest.mark.asyncio
async def test_three_private_calendars_and_receipts(tmp_path, bound, event):
    root = tmp_path.resolve()
    host, b, c = [client(bound,root,role,account) for role,account in
                  zip(["alice","bob","carol"],["alex","lee","sam"])]
    event.update(participants=["alex","lee","sam"],start="2030-06-30T23:30:00+08:00",end="2030-07-01T00:30:00+08:00")
    rows = {}
    res = executor(rows)
    for person in (b,c):
        assert "meeting-secretary" in (await read(res, person, "catalog"))["resources"]
        with pytest.raises(PermissionError):
            await read(res, person, "meeting-owner")
        assert "参会" in (await read(res, person, "meeting-secretary"))["body"]
        slot = dict(start=event["start"],end=event["end"],minutes=30)
        assert len((await invoke(res,person,"free",slot))["windows"]) == 1
        accepted = await grant(res, person, event)
        assert accepted["approved"]
        assert await calendar_for(person.connection.principal).month("2030-06") == []
        res.validate_reply(person, accepted["consent"])
        with pytest.raises(PermissionError):
            res.validate_reply(host, accepted["consent"])
        rows[person.turn.task] = dict(to=f"user/{person.sid}@example.org", profile_id="work",
                                     followup={"evidence": dict(question=accepted["consent"])})
    assert "meeting-owner" in (await read(res, host, "catalog"))["resources"]
    with pytest.raises(PermissionError):
        await invoke(res,host,"book",event)
    def signed():
        text = offer(host.options["catalog"],args("book",event),rows)
        return replace(host,approval=WriteApproval("call",text,time.time()+30))
    missing = rows.pop(c.turn.task)
    assert (await invoke(res,signed(),"book",event))["status"] == "missing_consents"
    rows[c.turn.task] = missing
    result = await invoke(res,signed(),"book",event)
    assert result["verified"] and (await invoke(res,signed(),"book",event))["status"] == "already_booked"
    data = dict(id=event["id"],source_ref=result["source_ref"])
    for person in (b,c):
        res = executor()  # New handler reads the previous explicit grant from disk.
        person.options["reply_context"]["history"] = [{"request":[json.dumps(data)]}]
        for wrong in (replace(person,sid="changed"),replace(person,identity="other"),
                      replace(person,turn=NS(**dict(vars(person.turn),task="unrelated")))):
            with pytest.raises(PermissionError):
                await invoke(res,wrong,"sync",data)
        with pytest.raises(PermissionError):
            await invoke(res,person,"sync",dict(data,source_ref="0"*32))
        assert (await invoke(res,person,"sync",data))["verified"]
        assert (await invoke(res,person,"sync",data))["status"] == "already_booked"
        assert not (await invoke(res,person,"free",slot))["windows"]
        assert (await invoke(res,person,"accept",dict(event,id="clash")))["status"] == "time_conflict"
    for person in (host,b,c):
        cal = calendar_for(person.connection.principal)
        assert await cal.month("2030-06") == await cal.month("2030-07") == [event]
        with pytest.raises(PermissionError):
            await invoke(res,person,"month",dict(month="2030-06"))


@pytest.mark.asyncio
async def test_declined_or_expired_cannot_sync(tmp_path,bound,event):
    person=client(bound,tmp_path.resolve(),"bob","lee")
    res=executor()
    assert await grant(res,person,event,False) == {"approved":False}
    assert not (await invoke(res,person,"accept",event))["approved"]
    with pytest.raises(PermissionError):
        await invoke(res,person,"sync",dict(id=event["id"],source_ref="0"*32))
    other=replace(person, turn=NS(**dict(vars(person.turn),task="tsk_new")))
    await grant(res,other,event)
    with ws.database(True) as db:
        db.execute("UPDATE decisions SET expires=0")
    with pytest.raises(PermissionError):
        await invoke(res,other,"sync",dict(id=event["id"],source_ref="0"*32))
    assert await calendar_for(person.connection.principal).month("2030-06") == []


@pytest.mark.asyncio
async def test_pinned_and_restricted(tmp_path,bound,event):
    tmp=tmp_path.resolve()
    root=shutil.copytree(EXAMPLES/"meeting/bob/workspace",tmp/"personal")
    person=client(bound,tmp,"bob","lee",root)
    p=person.connection.principal
    res=executor()
    for x in ("../policy.yaml","meeting-owner","unknown","materials/budget-2026.md"):
        with pytest.raises(PermissionError):
            await read(res,person,x)
    for address in ("alex/other@example.org","other/jiuwen@example.org"):
        assert "catalog" not in ws.attach({"tools":[]},p,person.turn,address)
    for field in ("org","agent","username","revision"):
        with pytest.raises(NotConfigured):
            calendar_for(replace(p,**{field:"different"}))
    path=root/"tools/calendar/main.js"
    saved=path.read_bytes()
    path.write_text("throw Error()")
    with pytest.raises(PermissionError):
        await calendar_for(p).month("2030-01")
    path.write_bytes(saved)
    plan=ws.binding(p)
    file=root/"playbooks/meeting-secretary.md"
    file.write_text("new workflow")
    with pytest.raises(PermissionError):
        await read(res,person,"meeting-secretary")
    updated=bound(p,folder=root)
    assert plan["version"] != updated["version"]
    with pytest.raises(PermissionError):
        await read(res,person,"meeting-secretary")
    person.options["catalog"]=ws.catalog(updated,p.agent,"secretary")
    assert (await read(res,person,"meeting-secretary"))["body"] == "new workflow"
    file.rename(tmp/"private.md")
    file.symlink_to(tmp/"private.md")
    with pytest.raises(PermissionError):
        await read(res,person,"meeting-secretary")
    with ws.database(True) as db:
        db.execute("DELETE FROM publication")
    with pytest.raises(PermissionError):
        await read(res,person,"catalog")


def test_no_host_apis_or_state_in_runtime():
    assert run("function invoke(){return [typeof std, typeof os, typeof fetch, typeof require, typeof process]}",{}) == ["undefined"]*5
    with pytest.raises(PermissionError):
        run("function invoke(){while(true){}}",{})


@pytest.mark.asyncio
async def test_budget_live_only(tmp_path,bound):
    tmp=tmp_path.resolve()
    root=shutil.copytree(EXAMPLES/"budget-qa/bob/workspace",tmp/"data")
    person=client(bound,tmp,"bob","lee",root)
    assert set(person.options["tools"]) == {"workspace_read"}
    doc=root/"materials/budget-2026.md"
    for expected in ("50","39"):
        body=(await read(executor(),person,"budget-summary"))["body"]
        assert expected in body and "费用明细" not in body
        doc.write_text(doc.read_text().replace("150","161").replace("50","39"))


@pytest.mark.asyncio
async def test_view_rpc(app,bound):
    user=app.connection.active.principal
    web=app.test_owner
    async def call(name,params):
        await web.methods["opa.session."+name](web.peer,"view",params,None)
        return web.result
    info=(await call("recover",{}))["payload"]
    assert info["userRevision"]==user.user_revision and info["state"]=="online"
    query=dict(view="calendar",month="2030-06")
    assert (await call("view",query))["payload"]=={"configured":False}
    bound(user)
    assert (await call("view",query))["payload"]==dict(configured=True,provider="workspace",events=[])
    assert not (await call("view",dict(query,owner="other")))["ok"]
    web.peer.verified_user_id="other"
    assert not (await call("view",query))["ok"]


@pytest.mark.parametrize("policy",list(EXAMPLES.glob("*/*/policy.yaml")))
def test_personal_policy_is_external(tmp_path,policy):
    scenario=policy.parent.parent.name
    cfg=settings(tmp_path,"user","desk")["service_config"]
    cfg["policy_refs"]={"desk":{"card":scenario}}
    policies=Policies(cfg,policy)
    stamp,profile=policies.profile(NS(org=cfg["organization"],agent="desk"),"card")
    assert stamp.policy_ref == scenario and profile["resources"]=={}
    assert "policy.yaml" not in ws.inspect_folder(policy.parent/"workspace")["pins"]
