"""Offline contract, authorization, session lifetime and E2A state-machine checks."""
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from opa_tool.collaboration.bindings import Bindings as WorkerBindings
import pytest_asyncio

from fixture_service import B, IDS, EXAMPLES, HERE, LOAN, TEST, NODES, Peer, QUESTIONS, Web, now, settings, synthetic
from opa_gateway_plugins.collaboration.bridge import envelope
from opa_tool_common.collaboration.contract_adapter import check
from opa_gateway_plugins.native_gateway.runtime import OPARuntime


@pytest.mark.parametrize("case", EXAMPLES["tools"])
def test_tool_examples(case):
    for kind in ("params", "result"):
        check(case["method"], kind, case[kind])


@pytest.mark.parametrize("case", json.loads((HERE/"negative.json").read_bytes()))
def test_contract_errors(case):
    with pytest.raises(ValueError):
        check(case["method"], case["kind"], case["value"])


class Transport:
    def __init__(self):
        self.target = NS(endpoint="test")
        self.opa_connection = (self.target, uuid4().hex)
        self.requests = []
        self.attempt = None
        self.bad_source = self.no_result = self.no_reply = self.duplicate = False

    async def refresh_opa_readiness(self):
        pass

    async def send_request(self, env, *, timeout):
        assert env.method in ("project.create", "session.create", "session.switch", "chat.interrupt")
        self.requests.append(env)
        if env.method == "chat.interrupt":
            assert env.params == {"intent": "cancel", "wait_for_stop": True}
            return NS(ok=True, payload={"success": True})
        if env.method == "project.create" and "project_dir" not in env.params:
            # Separate E2A hosts create the private project on the Worker.
            project = uuid4().hex
            return NS(ok=True, payload=dict(project_id=project, project_dir=f"/remote/private/{project}"))
        if env.method == "session.switch":
            assert env.params == {"session_id": env.session_id, "mode": "agent.work.normal"}
            return NS(ok=True, payload={"session_id": env.session_id})
        return NS(ok=True, payload=dict(project_id=uuid4().hex, session_id=uuid4().hex, persist_session=True))

    async def send_sourced_stream(self, env):
        self.requests.append(env)
        def emit(kind, **data):
            src = NS(session_id=env.session_id, target="elsewhere" if self.bad_source else self.target,
                     request_id=env.request_id)
            payload = dict(event_type=kind, **data)
            return NS(source=src, payload=NS(payload=payload, request_id=env.request_id, is_complete=False))
        if env.params.get("answers"):
            if not self.no_result:
                answer = env.params["answers"][0]
                yield emit("chat.tool_result", tool_call_id=answer["request_id"], tool_name=self.last_tool)
        elif not self.no_reply:
            name, args = self.attempt or ("opa_reply", dict(type="final", content="周三。"))
            self.last_tool = name
            item = emit("chat.client_tool_request", source="client_tool_interrupt",
                        request_id="call_01", interrupt_id="wait_01", tool_name=name, arguments=args)
            if hasattr(self, "hook"):
                # Transport fixture supplies the signed review normally produced by OPARail.
                from opa_tool.collaboration.extended.review import assess
                async def reviewer(payload, policy):
                    return "allow"
                binding = self.hook.bindings
                if binding.remote:
                    from copy import deepcopy
                    WorkerBindings().receive(env.session_id, env.request_id, deepcopy(env.params))
                grant = WorkerBindings().read(env.session_id, env.request_id)
                if name not in grant["tools"]:
                    yield item  # Deliberately submit an untrusted role mismatch to the Hook.
                    return
                proof = await assess(name, args, grant, reviewer, tool_call_id="call_01")
                if proof:
                    proof["tag"] = binding.review_tag(env.session_id, proof["fingerprint"], proof["action"])
                    item.payload.payload["client_tool"] = {"opa_review": proof}
            yield item
            if self.duplicate:
                yield item
        yield emit("chat.final", content="not a reply")


@pytest_asyncio.fixture
async def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("OPA_BINDING_DIR", str(tmp_path/"grants"))
    monkeypatch.setenv("OPA_BINDING_KEY", uuid4().hex)
    apps = []
    for user, agent in (("hdlinyue","linyue-work"), ("hdsunlan","sunlan-work")):
        app = OPARuntime(settings(tmp_path, user, agent), Peer, synthetic)
        await app.configure(enqueue_message=None)
        app.bind_client(Transport())
        app.client.hook = app.hook
        await app.start()
        apps.append(app)
        web = Web(user)
        app.register_web(web)
        await web.login()
    try:
        yield apps
    finally:
        for app in apps:
            await app.close()
        NODES.clear()


async def send(app, card=LOAN, text=QUESTIONS[0], sid="owner", env=None):
    app.client.attempt = ("opa_send", dict(to=B, profile_id=IDS[card], parts=text, allow_forward=False))
    env = env or envelope("chat.send", "hdlinyue", sid, query="test")
    return [chunk async for chunk in app.stream(app.client, env)]


@pytest.mark.asyncio
async def test_reuse_by_reception_not_task(pair):
    a, b = pair
    await send(a)
    b.client.attempt = ("opa_reply", dict(content="周五。"))
    await send(a, TEST, QUESTIONS[1])
    b.client.attempt = None
    await send(a, text=QUESTIONS[2])
    await send(a, sid="other-owner")
    s1, s2, s3, s4 = b.service.sessions
    assert s1 == s3 and len({s1,s2,s4}) == 3
    assert [c.turn for _, c in b.service.confirmations] == [c.turn for _, c in b.service.calls]
    assert [ctx.turn.task for _, ctx in b.service.calls] == ["tsk_1","tsk_2","tsk_3","tsk_4"]
    assert all(e.params["persist_session"] for e in b.client.requests if e.method == "session.create")
    with pytest.raises(PermissionError):
        b.store.owner(s1, "forged")
    assert not list(b.bindings.root.glob("*.grant"))


@pytest.mark.asyncio
async def test_close_mismatch_replay_and_expiry(pair):
    a, b = pair
    await send(a)
    ref, req, guard, binding = b.service.incoming[0]
    n = len(b.client.requests)
    for field in ("task_deadline", "valid_until"):
        expired = replace(req, message={**req.message, field: (now()-timedelta(seconds=1)).isoformat()})
        with pytest.raises(PermissionError):
            await b.sessions.open_secretary(binding, expired, guard=guard)
    short = replace(req, message=dict(req.message, valid_until=(now()-timedelta(seconds=1)).isoformat()))
    b.sessions._resolve(binding, short, guard, admitting=False)
    with pytest.raises(PermissionError):
        b.sessions._resolve(binding, replace(short, message=dict(short.message, task_deadline=short.message["valid_until"])),
                            guard, admitting=False)
    for wrong in [replace(binding, card_name=TEST), replace(binding, policy_ref="bank-test")]:
        with pytest.raises(PermissionError):
            await b.sessions.open_secretary(wrong, req, guard=guard)
    for bad in [replace(guard, conversation_expires_at=now()-timedelta(seconds=1)),
                replace(guard, policy=replace(guard.policy, restriction_epoch=2))]:
        with pytest.raises(PermissionError):
            await b.sessions.submit_turn(ref, req, turn_id="bad", guard=bad)
    with pytest.raises(PermissionError):
        await b.sessions.submit_turn(ref, req, turn_id="duplicate", guard=guard)
    with pytest.raises(PermissionError):
        await b.sessions.close_secretary(replace(ref, card_name=TEST), "wrong-card")
    await b.sessions.close_secretary(ref, "owner")
    with pytest.raises(PermissionError):
        await b.sessions.open_secretary(binding, req, guard=guard)
    assert len(b.client.requests) == n + 1
    assert b.client.requests[-1].method == "chat.interrupt"


@pytest.mark.asyncio
async def test_revoke_before_submit(pair, tmp_path):
    a, b = pair
    await send(a)
    ref, req, guard, binding = b.service.incoming[0]
    copy = tmp_path/"updated.yaml"
    copy.write_text(b.policies.path.read_text().replace("enabled: true", "enabled: false"))
    b.policies.path = copy
    with pytest.raises(PermissionError):
        await b.sessions.open_secretary(binding, req, guard=guard)
    with pytest.raises(PermissionError):
        await b.sessions.submit_turn(ref, req, turn_id="revoked", guard=guard)


@pytest.mark.asyncio
async def test_no_implicit_reply_or_extra_egress(pair):
    a, b = pair
    b.client.no_reply = True
    await send(a)
    assert not b.service.replies
    b.client.no_reply = False
    b.client.attempt = ("opa_reply", dict(content="机密"))
    await send(a)
    assert not b.service.calls
    await send(a, text="机密")
    assert len(a.service.calls) == 2


@pytest.mark.asyncio
async def test_dedup_and_no_blind_redelivery(pair):
    a, b = pair
    a.client.duplicate = b.client.duplicate = True
    env = envelope("chat.send", "hdlinyue", "owner", query="test")
    await send(a, env=env)
    with pytest.raises(PermissionError):
        await send(a, env=env)
    assert len(a.service.calls) == len(b.service.calls) == 1


@pytest.mark.asyncio
async def test_no_tool_result_is_not_consumption(pair):
    a, b = pair
    a.client.no_result = True
    with pytest.raises(ConnectionError):
        await send(a)
    assert a.store.one("SELECT state FROM calls")[0] == "delivery_unknown"
    assert len(b.service.replies) == 1


@pytest.mark.asyncio
async def test_no_origin_no_call(pair):
    a, _ = pair
    a.client.bad_source = True
    with pytest.raises(PermissionError):
        await send(a)
    assert not a.service.calls


@pytest.mark.asyncio
async def test_reconnect_and_stale_activation(pair):
    a, _ = pair
    first = a.connection.active
    a.client.opa_connection = (a.client.target, "new")
    with pytest.raises(PermissionError):
        await send(a)
    await a.connection.sync()
    latest = a.connection.active
    assert latest.source.generation > first.source.generation
    with pytest.raises(PermissionError):
        a.connection.verify(first)
    a.service.version = 1
    a.service.active = first
    await a.connection._event("get_state", a.connection.login_context)
    a.connection.verify(latest)


@pytest.mark.asyncio
async def test_isolation_mandatory(pair):
    a, b = pair
    b.sessions.verify_isolation = lambda *_: False
    await send(a)
    answer, = a.client.requests[-1].params["answers"]
    assert answer["result"]["is_error"]
    assert json.loads(answer["result"]["content"][0]["text"])["error"]["reason"] == "not_permitted"
    assert not b.client.requests and not b.service.replies


@pytest.mark.asyncio
async def test_no_legacy_tool_authorization(pair):
    a, _ = pair
    a.client.attempt = ("opa_reply", dict(content="周三。"))
    with pytest.raises(PermissionError):
        async for _ in a.stream(a.client, envelope("chat.send", "hdlinyue", "owner")):
            pass
    assert not a.service.calls


@pytest.mark.asyncio
async def test_unverified_login_and_wrong_connection(pair):
    a, _ = pair
    for uid in ("hdlinyue", "other"):
        web = Web(uid)
        a.register_web(web)
        web.peer._jiuwen_ws_id = "second-window"
        await web.methods["opa.login"](web.peer, "snapshot", {"action": "get_state"}, None)
        assert not web.result["ok"]
        assert "binding_ref" not in str(web.result)


@pytest.mark.asyncio
async def test_revoked_source_never_reaches_service(pair):
    a, _ = pair
    a.client.opa_connection = None
    await a.connection.sync()
    assert not a.connection.active
    env = envelope("chat.send", "hdlinyue", "owner", query="test", plugin_names=["opa-collaboration"])
    with pytest.raises(PermissionError):
        await send(a, env=env)
    assert not a.client.requests


@pytest.mark.asyncio
async def test_incomplete_interruption_cannot_repeat_dispatch(pair):
    a, b = pair
    a.client.no_result = True
    env = envelope("chat.send", "hdlinyue", "owner", query="test")
    with pytest.raises(ConnectionError):
        await send(a, env=env)
    a.client.no_result = False
    with pytest.raises(PermissionError):
        await send(a, env=env)
    assert len(b.service.incoming) == 1


@pytest.mark.asyncio
async def test_disallowed_cross_card_and_task_context(pair):
    a, b = pair
    await send(a)
    ref, req, guard, binding = b.service.incoming[0]
    other = replace(req, message=dict(req.message, cardName=TEST))
    with pytest.raises(PermissionError):
        await b.sessions.open_secretary(binding, other, guard=guard)
    with pytest.raises(PermissionError):
        await b.sessions.submit_turn(replace(ref, agent="attacker"), req, guard=guard, turn_id="new")
    assert await b.sessions.inspect_turn(ref, turn_id="turn-1", message_id="other") == "unknown"
    assert await b.sessions.inspect_turn(ref, turn_id="never", message_id="new") == "not_started"
    assert b.restricted(envelope("session.delete", "hdsunlan", session_ids=[ref.session]))
    assert b.restricted(envelope("chat.send", "hdsunlan", ref.session))


@pytest.mark.asyncio
async def test_preserves_web_request_number(pair):
    a, _ = pair
    env = envelope("chat.send", "hdlinyue", "owner", query="test")
    output = await send(a, env=env)
    assert {chunk.request_id for chunk in output} == {env.request_id}
    assert a.client.requests[-1].request_id != env.request_id
    assert a.client.requests[-1].params["source"] == "client_tool_interrupt"


def test_invalid_config_must_not_open(tmp_path):
    from opa_gateway_plugins.collaboration.policy import Policies
    for key in ("disclosure_policy_ref", "state_protection_ref"):
        cfg = settings(tmp_path, "hdlinyue", "linyue-work")
        cfg["service_config"][key] = ""
        with pytest.raises(ValueError, match="config_invalid"):
            Policies(cfg["service_config"], cfg["policy_file"])


def test_install_single_plugin(tmp_path, monkeypatch):
    from jiuwenswarm.server.runtime import extension_package_manager as packages
    from opa_tool.install_owner import install_collaboration
    monkeypatch.setattr(packages, "get_local_root", lambda _: tmp_path)
    installed = []
    monkeypatch.setattr(packages, "install_plugin_package", installed.append)
    install_collaboration()
    from opa_tool_common.collaboration.extended import PLUGIN, ALL
    assert installed == [{"id": PLUGIN}]
    path = tmp_path / PLUGIN
    manifest = json.loads((path/"manifest.json").read_bytes())
    assert set(manifest["metadata"]["plugin_runtime"]["direct_tools"]) == ALL
    assert len(manifest["tools"]) == len(ALL)
    assert (path/"extended.py").is_file()
