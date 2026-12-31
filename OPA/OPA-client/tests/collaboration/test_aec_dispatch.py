"""Exercise aec2555's real dispatch and ledger in memory, with no production fallback.

The old service owns both test agents and creates the secretary claim itself.
Only this fixture translates a pre-bound old Context to the test's new identities.
This test adapter is never installed with the plugin.
"""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from opa_service import Context, OPAService
from opa_gateway_plugins.collaboration.extended.actions import Actions
from opa_gateway_plugins.collaboration.contracts import WebContext
from test_phase2 import LOAN, SENDER, app, c, call, permission_event, secretary


SECRETARY = "sunlan-work/jiuwen@bank.example"
CARD = {"work": LOAN}


class LocalHost:
    ready = True

    def __init__(self):
        self.started = asyncio.get_running_loop().create_future()
        self.done = asyncio.Event()
        self.keys = {a: ("v1", Ed25519PrivateKey.generate()) for a in (SENDER, SECRETARY)}

    async def start(self, receive=None, page=None):
        pass

    async def stop(self):
        pass

    async def heartbeat(self, agent, connection):
        pass

    async def resolve(self, sender, target, refresh, profile_id=None):
        return dict(agent_id=target, profile_id=profile_id)

    async def public_key(self, agent, kid, **options):
        assert kid == "v1"
        return self.keys[agent][1].public_key()

    async def run(self, ctx, msg):
        self.started.set_result((ctx, msg))
        await self.done.wait()

    async def close(self, agent, session):
        pass

    def authorize(self, ctx, target, content):
        # Require a genuine ledger confirmation before the signed reply can be sent.
        return "confirm"


async def decide(owner, task, kind, **fields):
    async with asyncio.timeout(3):
        while not task.done():
            result = await owner.rpc("snapshot")
            assert result["ok"], result
            items = [i for i in result["payload"]["items"] if i["type"] == kind]
            if items:
                item, = items
                assert item["profile_id"] == "work" and "cardName" not in item and "session" not in item and "native" not in item
                key = item["interaction_id"]
                if kind == "confirm":
                    assert SENDER in item["content"] and "工资" in item["content"]
                action = await owner.rpc("action", interaction_id=key, **fields)
                assert action["ok"], action
                return key, await task
            await asyncio.sleep(.01)
        raise AssertionError(await task)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_real_aec_service_inbox_and_authorized_reply(app, monkeypatch, explicit):
    host = LocalHost()
    service = OPAService(center=host, host=host, transport=host, keys=host.keys,
        profiles={a: {"work": dict(enabled=True, version="1", generation=0)} for a in host.keys},
        state_store=SimpleNamespace(path=":memory:", encrypt=json.dumps, decrypt=json.loads), wait_seconds=10)
    await service.start()
    jobs = []

    def start(coro):
        jobs.append(asyncio.create_task(coro))
        return jobs[-1]

    try:
        for a in host.keys:
            await service.dispatch(dict(type="ready"), Context("gateway", a, "1"))
        outgoing = start(service.dispatch(dict(type="tool", tool="opa_send",
            arguments=dict(to=SECRETARY, profile_id="work", parts="hello", allow_forward=False)),
            Context("e2a", SENDER, "1", "chat", "owner", "send")))
        await asyncio.wait([outgoing, host.started], timeout=3, return_when=asyncio.FIRST_COMPLETED)
        if outgoing.done():
            raise AssertionError(await outgoing)
        bound, msg = host.started.result()
        assert bound.claim and bound.agent == SECRETARY
        base = secretary(app)
        ctx = replace(base, sid=bound.session, turn=replace(base.turn, task=bound.task,
            message_id=bound.request_id, conversation_id=msg["conversation_id"], card_name=CARD[bound.profile_id]))
        ctx.options["reply_context"] = app.hook.actions.replies.bind(ctx.sid, ctx.identity, ctx.turn, msg)
        seen = []

        async def dispatch(req, tc):
            if not isinstance(tc, (c.ToolContext, WebContext)):
                return await lifecycle(req, tc)
            assert tc.connection == ctx.connection
            who = tc.connection.principal
            assert f"{who.agent}/jiuwen@{who.org}" == bound.agent
            if isinstance(tc, WebContext):
                return await service.dispatch(req, Context("web", bound.agent, tc.web_connection_id, role="owner"))
            assert tc.turn == ctx.turn and tc.session_id == bound.session and tc.role == bound.role
            old = replace(bound, call=tc.call_id)
            if isinstance(req, c.ToolRequest):
                seen.append((req.tool_name, tc))
                data = await service.dispatch(dict(type="tool", tool=req.tool_name, arguments=req.arguments), old)
                return c.ToolResult(payload=data)
            assert req["type"] == "approval" and req["native"]["request_id"] == tc.request_id
            return await service.dispatch(req, old)

        lifecycle = app.service.dispatch
        monkeypatch.setattr(app.service, "dispatch", dispatch)
        app.hook.actions = Actions(dispatch, app.hook, app.web.notify)
        owner = app.test_owner
        notice = await call(app, ctx, "opa_notify", dict(type="notice", content="接待中"))
        assert notice["accepted"]
        key, answer = await decide(owner, start(call(app, ctx, "opa_notify", dict(type="ask", content="时间？"))),
                                   "ask", answer="下午")
        assert answer == dict(interaction_id=key, answer="下午")
        assert not (await owner.rpc("action", interaction_id=key, answer="重复回答"))["ok"]
        assert (await owner.rpc("status", interaction_id=key))["payload"]["state"] == "consumed"

        approvals = app.hook.actions.approvals
        args = dict(path="a.txt")
        event = dict(permission_event("req", args), tool_name="secretary_read", tool_args=args)
        tc = app.hook._host_context(ctx, "envelope", "req", event["interrupt_id"])
        key, native = await decide(owner, start(approvals.native(ctx, tc, event, lambda: None)),
                                   "permission", decision="approve", scope="session")
        assert native["answers"][0]["selected_options"] == ["allow_once"]
        assert (await owner.rpc("status", interaction_id=key))["payload"]["state"] == "accepted"
        await approvals.settle(ctx.sid, "consumed", tc.call_id)
        assert (await owner.rpc("status", interaction_id=key))["payload"]["state"] == "consumed"
        grant, = (await owner.rpc("grants"))["payload"]["items"]
        assert grant["interaction_id"] == key
        assert (await owner.rpc("revoke", interaction_id=key))["ok"]
        assert not (await owner.rpc("grants"))["payload"]["items"]

        if explicit:
            args = dict(type="confirm", content="确认外发", outbound=dict(to=SENDER, parts="工资"))
            _, accepted = await decide(owner, start(call(app, ctx, "opa_notify", args)), "confirm", decision="approve")
            assert accepted["approved"]
            assert args["outbound"]["parts"] == "工资"
            receipt = await asyncio.wait_for(call(app, ctx, "opa_reply", dict(content="工资")), 2)
        else:
            _, receipt = await decide(owner, start(call(app, ctx, "opa_reply", dict(content="工资"))),
                                      "confirm", decision="approve")
        assert receipt == dict(receipt="accepted", task_state="completed")
        assert [name for name, _ in seen] == ["opa_notify"] * 3 + ["opa_reply"]
        confirm, reply = seen[-2][1], seen[-1][1]
        assert confirm.call_id != reply.call_id
        if not explicit:
            assert replace(confirm, call_id=reply.call_id) == reply
        assert (await outgoing)["status"] == "replied"
    finally:
        host.done.set()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await service.stop()
