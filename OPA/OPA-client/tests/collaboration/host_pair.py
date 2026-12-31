"""Two actual Gateway native clients and two real Work servers, test Service and model."""
import asyncio
from dataclasses import replace
from contextlib import AsyncExitStack, aclosing
import os
import json
from pathlib import Path
import sys
import logging
import time
from importlib.resources import files

from fixture_service import B, IDS, LOAN, TEST, NODES, settings
from phase2_peer import Owner as Web
from opa_gateway_plugins.collaboration.bridge import envelope
from opa_tool_common.collaboration import PLUGIN_ID
from agent_gateway.extensions.loader import ExtensionLoader
from agent_gateway.extensions.registry import ExtensionRegistry
from agent_gateway.southbound.orchestration.client import assemble_client
from agent_gateway.startup.deployment_profile import resolve_deployment_profile


CORE = os.getenv("OPA_TEST_CORE") == "1"
NATIVE = os.getenv("OPA_TEST_NATIVE") == "1"
WORKSPACE = os.getenv("OPA_TEST_WORKSPACE") == "1"
NATIVE_COUNT = 3 * NATIVE + 2 * WORKSPACE
DECISIONS = 4 + NATIVE_COUNT


async def connect(stack, root, uri, user, agent):
    cfg = {"gateway": {"opa_local_integration": settings(root, user, agent), "agent_client": {"type": "opa"}}}
    cfg["gateway"]["opa_local_integration"].update(
        policy_file=str(Path(__file__).resolve().parents[2] / "tests/collaboration/fixtures/secretary-phase2.yaml"),
        service_factory="core_peer:make_service" if CORE else "phase2_peer:ExtendedPeer")
    if WORKSPACE and agent == "sunlan-work":
        import yaml
        settings_opa = cfg["gateway"]["opa_local_integration"]
        profile = yaml.safe_load(Path(settings_opa["policy_file"]).read_text())
        share = root / "team"
        share.mkdir()
        (share / "public.txt").write_text("shared-file-received")
        resources = profile["profiles"]["bank-loan"]["resources"]
        resources["shares"] = {"team": dict(root=str(share.resolve()), read=["public.txt"])}
        settings_opa["policy_file"] = str(root / "test-policy.yaml")
        Path(settings_opa["policy_file"]).write_text(yaml.safe_dump(profile))
    registry = ExtensionRegistry(None, cfg, logging.getLogger(), callback_framework_factory=object)
    app, = await ExtensionLoader(registry).load_extension(files("opa_gateway_plugins").joinpath("gateway_app"))
    client = assemble_client(registry.get_agent_server_client_extension(), profile=resolve_deployment_profile(cfg), uri=uri)
    assert client is app.get_client()
    async def receive_push(event):
        # The test uses only streaming ClientTool events. Never deliver a second time from push.
        pass

    client.set_server_push_handler(receive_push)
    if agent == "linyue-work":
        await client.connect(uri)
    stack.push_async_callback(client.disconnect)
    stack.push_async_callback(app.shutdown)
    web = Web(user)
    registry.bind_application_plugins(web, agent_client=client)
    await app.startup
    await web.login()
    if agent == "sunlan-work":
        assert web.result["payload"]["state"] == "pending"
        await client.connect(uri)
    async with asyncio.timeout(48):
        while app.runtime.connection.state != "active":
            await asyncio.sleep(0.4)
    assert client.agent_ready
    if os.getenv("OPA_BINDING_MODE") == "e2a":
        assert client.shared_directory_layout is client.raw.shared_directory_layout is False
    consumer = asyncio.create_task(web.handle_pending())
    async def stop_consumer():
        consumer.cancel()
        results = await asyncio.gather(consumer, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError), results
    stack.push_async_callback(stop_consumer)
    print("Active", agent, flush=True)
    return client


async def trace_send(client, env):
    """Observe the real OPA stream, dispatcher and business transport independently."""
    requests, submissions = [], []
    actions = client.app.runtime.hook.actions
    stream, dispatch = client.raw.send_sourced_stream, actions.dispatch

    async def trace_stream(request):
        async with aclosing(stream(request)) as chunks:
            async for chunk in chunks:
                event = chunk.payload.payload or {}
                if event.get("event_type") == "chat.client_tool_request" and event.get("tool_name") == "opa_send":
                    requests.append((event["request_id"], event["interrupt_id"],
                                     "opa_check" in (event.get("client_tool") or {})))
                yield chunk

    async def trace_dispatch(request, context):
        if getattr(request, "tool_name", None) == "opa_send":
            submissions.append(context.request_id)
        return await dispatch(request, context)

    start = time.monotonic()
    client.raw.send_sourced_stream, actions.dispatch = trace_stream, trace_dispatch
    try:
        items = [c.payload async for c in client.send_request_stream(env)]
    finally:
        client.raw.send_sourced_stream, actions.dispatch = stream, dispatch
    elapsed = time.monotonic() - start
    assert elapsed >= 44 and len(requests) >= 3
    assert len({r[0] for r in requests}) == 1 and len({r[1] for r in requests}) == len(requests)
    assert not requests[0][2] and all(r[2] for r in requests[1:])
    assert submissions == [requests[0][0]]
    calls = [p for p in items if p.get("event_type") == "chat.tool_call"]
    assert len(calls) == 1 and "opa_send" in str(calls[0])
    assert "client_gone" not in str(items) and "opa_wait" not in str(items) and "opa_check" not in str(items)
    print(f"PASS {elapsed:.2f}s, one model call to opa_send, {len(requests)} E2A requests "
          f"(initial + {len(requests)-1} checks), one Service dispatch", flush=True)
    return items


async def run():
    root = Path(os.environ["OPA_TEST_ROOT"])
    async with AsyncExitStack() as stack:
        a, b = await asyncio.gather(connect(stack, root, sys.argv[1], "hdlinyue", "linyue-work"),
                                    connect(stack, root, sys.argv[2], "hdsunlan", "sunlan-work"))
        cleanup = []
        native_request = b.raw.send_request
        async def checked_request(request, **kwargs):
            response = await native_request(request, **kwargs)
            if request.method == "chat.interrupt":
                cleanup.append(response)
            return response
        b.raw.send_request = checked_request
        res = await a.send_request(envelope("session.create", "hdlinyue", create_token="opa-owner-test",
                     persist_session=True, work_mode="work", mode="agent.work.normal", plugin_names=[PLUGIN_ID]),
                     timeout=20)
        assert res.ok and res.payload["persist_session"]
        sid = res.payload["session_id"]
        peer = None if CORE else NODES["sunlan-work"]
        for i in range(6):
            env = envelope("chat.send", "hdlinyue", sid, query="OWNER_CASE_" + str(i), work_mode="work",
                           mode="agent.work.normal")
            env.channel_context = {"ws_id": "web-hdlinyue"}
            if os.getenv("OPA_TEST_LONG_WAIT") and i == 2:
                items = await trace_send(a, env)
            else:
                items = [c.payload async for c in a.send_request_stream(env)]
            assert all(p.get("event_type") != "chat.client_tool_request" for p in items)
            results = [p for p in items if p.get("event_type") == "chat.tool_result"]
            print("Round", i, [p.get("rendered_result") for p in results], flush=True)
            if os.getenv("OPA_TEST_BATCH") and i == 0:
                assert len(results) == 2 and all(p["success"] for p in results), str(items)[-750:]
                found = {p["tool_name"]: json.loads(p["rendered_result"]) for p in results}
                assert len(found["opa_find"]["cards"]) == 2 and found["opa_task"] == {"tasks": []}
                assert len(NODES["linyue-work"].sent) == 2
                print("PASS fast and slow siblings, two dispatches and two final results", flush=True)
            else:
                assert len(results) == 1 and results[0]["success"], str(items)[-750:]
            if CORE:
                body = json.loads(results[0]["rendered_result"])
                if i == 0:
                    assert [(row["agent_id"], row["profile_id"]) for row in body["cards"]] == [
                        (B, IDS[LOAN]), (B, IDS[TEST])]
                elif i in (1, 2, 3):
                    assert body["status"] == "replied"
                    assert ("周五。" if i == 2 else "周三。") in body["reply"]["parts"][0]["text"]
                elif i == 4:
                    assert len(body["tasks"]) == 3 and all(r["state"] == "completed" for r in body["tasks"])
                else:
                    assert body["closed"]
                async with asyncio.timeout(5):
                    while b.app.runtime.service.host.turns:
                        await asyncio.sleep(0.05)
        if CORE:
            reqs = [m for m in a.app.runtime.service.core.transport.sent if m["kind"] == "request"]
            assert [m["profile_id"] for m in reqs] == ["reg_01", "reg_02", "reg_01"]
            assert len(set(m["task"] for m in reqs)) == 3
            relations = [m["conversation_id"] for m in reqs]
            assert relations[0] == relations[2] != relations[1]
            assert b.app.runtime.store.one("SELECT COUNT(DISTINCT sid) FROM core_sessions")[0] == 2
            assert b.app.channel.actions == DECISIONS, b.app.channel.actions
            assert b.app.runtime.store.one("SELECT COUNT(*) FROM host_receipts WHERE state='consumed'")[0] == DECISIONS
            assert b.app.runtime.store.one("SELECT COUNT(*) FROM sessions WHERE state='closed'")[0] == 1
            closed = next(r for r in b.app.runtime.service.core.db.rows("inbox") if r["closed"])
            assert closed.get("released"), [r.payload for r in cleanup]
            sid = b.app.runtime.store.one("SELECT sid FROM sessions WHERE state='closed'")[0]
            history = await b.raw.send_request(envelope("session.preview", "hdsunlan", sid,
                                                        session_id=sid, count=10), timeout=20)
            assert history.ok and history.payload["preview_messages"], "closing must retain host history"
            if WORKSPACE:
                written, = b.app.runtime.store.root.glob("workspace-*/slots.txt")
                assert written.read_text() == "fixture-approved-write"
                print("PASS one approved workspace write and one shared read", flush=True)
            for app, count in ((a.app, 6), (b.app, 4 + NATIVE_COUNT + 2 * WORKSPACE)):
                assert app.runtime.store.one("SELECT COUNT(*) FROM calls WHERE state='consumed'")[0] == count
            print("PASS Core dispatch, two profiles, three tasks, two secretary sessions, verified Web decisions, close")
            return
        assert len(set(peer.sessions)) == 2 and peer.sessions[0] == peer.sessions[2]
        assert [t.turn.card_name for _, t in peer.calls] == [LOAN, TEST, LOAN]
        assert peer.replies == {"msg_1": ("tsk_1", "周三。"), "msg_2": ("tsk_2", "周五。"),
                                "msg_3": ("tsk_3", "周三。")}
        expected = 6 + int(bool(os.getenv("OPA_TEST_BATCH")))
        for app, count in ((a.app, expected), (b.app, 4 + NATIVE_COUNT)):
            n = app.runtime.store.one("SELECT COUNT(*) FROM calls WHERE state='consumed'")[0]
            assert n == count
        print("PASS 2 profiles / 3 tasks / 2 persistent secretary sessions", flush=True)
        assert b.app.channel.actions == DECISIONS
        assert not any(isinstance(req, dict) and req["type"] in {"usage", "delivery"}
                       for req, _ in peer.requests)
        assert [item.state for item in peer.inbox.values()] == ["accepted"] * DECISIONS
        for key in peer.inbox:
            status = await b.app.channel.rpc("status", interaction_id=key)
            assert status["payload"]["state"] == "consumed"
        assert sorted(item.kind for item in peer.inbox.values()) == ["ask", "confirm", "confirm", "confirm"] + ["permission"] * NATIVE_COUNT
        print("PASS six tools / native policy / owner answer / disclosure confirmation", flush=True)
        counts = b.app.runtime.store.one(
            "SELECT COUNT(*), SUM(tokens = 0), SUM(tokens = 22), SUM(tokens) FROM usage")
        assert counts[0] >= 7 + NATIVE_COUNT and tuple(counts)[1:] == (counts[0] - 7, 7, 154)
        print("PASS local receipts and usage without optional Service reports", flush=True)
        print(f"PASS 154 tokens across {counts[0]} streams, no duplicate on permission resumption", flush=True)
        # Re-create the receiving Gateway application and switch to a stored Work session.
        session, request, old_guard, binding = peer.incoming[-1]
        await b.app.shutdown()
        await b.disconnect()
        await connect(stack, root, sys.argv[2], "hdsunlan", "sunlan-work")
        restarted = NODES["sunlan-work"]
        assert restarted is not peer
        try:
            await restarted.runtime.open_secretary(binding, request, guard=old_guard)
        except PermissionError:
            pass
        else:
            raise AssertionError("stale connection accepted")
        guard = replace(old_guard, connection=restarted.active)
        assert await restarted.runtime.open_secretary(binding, request, guard=guard) == session
        assert await restarted.runtime.inspect_turn(session, turn_id="turn-3", message_id="msg_3") == "ended"
        print("PASS Gateway extension restart, stale binding rejected, session restored", flush=True)


if __name__ == "__main__":
    asyncio.run(run())
