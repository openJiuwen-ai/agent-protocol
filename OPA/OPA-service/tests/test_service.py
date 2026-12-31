import asyncio
from dataclasses import replace
import json
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from tempfile import TemporaryDirectory

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from opa_service import Context, NotDelivered, OPAService, OutcomeUnknown, TaskRejected
from opa_service.core.protocol import SCHEMA

A, B, C = ("a/main@example.org", "b/main@example.org", "c/main@example.org")
OWNER = Context("e2a", A, "1", "chat", "owner", "send")


async def tool(service, ctx, name="opa_send", **args):
    if name in ("opa_send", "opa_close") and "task" not in args:
        args.setdefault("profile_id", "work")
    return await service.dispatch(dict(type="tool", tool=name, arguments=args), ctx)


class Network:
    ready = True

    def __init__(self, peers, agents):
        self.peers, self.agents = peers, agents
        self.sent = []
        self.drop = False
        self.stale = False
        self.unknown = False

    async def start(self, receive, page):
        for agent in self.agents:
            self.peers[agent] = (receive, page)

    async def stop(self):
        pass

    async def send(self, card, msg):
        self.sent.append(msg)
        if self.stale:
            self.stale = False
            raise NotDelivered()
        if self.drop:
            raise ConnectionError()
        receipt = await self.peers[card["agent_id"]][0](msg)
        if self.unknown:
            raise ConnectionError()
        return receipt

    async def sync(self, card, query):
        return await self.peers[card["agent_id"]][1](query)


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.keys = {a: ("v1", Ed25519PrivateKey.generate()) for a in (A, B, C)}
        self.peers, self.turns, self.closed = {}, [], []
        self.now = 1800000000
        self.action = "final"
        self.recovery = "unknown"
        self.probes = []
        self.resumes = []

    async def make(self, *agents, path=":memory:", clock=None, **timeouts):
        store = SimpleNamespace(path=path, encrypt=json.dumps, decrypt=json.loads)
        net = Network(self.peers, agents)
        host = SimpleNamespace(run=self.execute, close=self.close, authorize=self.authorize,
                               recover=self.recover, resume=self.resume)
        profiles = {agent: {p: dict(enabled=True, version="1", generation=0) for p in ("work", "budget")}
                    for agent in agents}
        service = OPAService(center=self, profiles=profiles, signed_probes=getattr(self, "signed_probes", False), host=host, transport=net, state_store=store,
                             keys={a: self.keys[a] for a in agents}, clock=clock or (lambda: self.now),
                             wait_seconds=timeouts.pop("wait_seconds", 0.15), **timeouts)
        await service.start()
        self.addAsyncCleanup(service.stop)
        for agent in agents:
            await service.dispatch(dict(type="ready"), Context("gateway", agent, "1"))
        return service

    async def test_public_service_requires_explicit_legacy_arguments(self):
        from opa_service.service import LegacyOPAService as Previous, OPAService as Entry
        from opa_service.legacy import LegacyOPAService

        self.assertIs(Previous, LegacyOPAService)
        self.assertIs(Entry, OPAService)
        self.assertIsNot(Entry, LegacyOPAService)
        with self.assertRaises(TypeError):
            Entry()

    async def test_previous_ledger_is_reused_in_place(self):
        import sqlite3
        with TemporaryDirectory() as root:
            path = Path(root) / "previous.db"
            db = sqlite3.connect(path)
            try:
                with db:
                    db.execute("CREATE TABLE opa_v2 (category TEXT, id TEXT, body BLOB, PRIMARY KEY(category,id))")
                    db.execute("INSERT INTO opa_v2 VALUES (?,?,?)",
                               ("native", json.dumps([A, "chat"]), json.dumps({"session": "saved"})))
                svc = await self.make(A, path=path)
                self.assertEqual(svc.db.get("native", [A, "chat"]), {"session": "saved"})
                with svc.db.transaction():
                    svc.db.put("native", [A, "next"], {"session": "second"})
                await svc.stop()
                self.assertEqual(db.execute("SELECT count(*) FROM opa_v2").fetchone()[0], 2)
                self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='opa_ledger'").fetchone())
            finally:
                db.close()

    async def heartbeat(self, agent, connection):
        pass

    async def resolve(self, sender, target, refresh, profile_id=None):
        return {"agent_id": target, "profile_id": profile_id}

    async def public_key(self, agent, kid, *, requester, historical=False):
        self.assertEqual(kid, "v1")
        return self.keys[agent][1].public_key()

    def authorize(self, ctx, target, content):
        pass

    async def close(self, agent, session):
        self.closed.append(session)

    async def recover(self, ctx, msg, checkpoint):
        self.probes.append(checkpoint)
        return self.recovery

    async def resume(self, ctx, msg):
        self.resumes.append(ctx)
        if self.action == "ask_owner":
            result = await tool(self.b, replace(ctx, call="ask"), "opa_notify",
                                type="ask", content="Which date?")
            self.answer = result["answer"]
        await tool(self.b, replace(ctx, call="reply"), "opa_reply", content="ok", type="final")

    async def execute(self, ctx, msg):
        self.turns.append((ctx, msg))
        if self.action == "forward" and ctx.agent == B:
            self.child = await tool(self.b, replace(ctx, call="forward", targets=(C,)), to=C, parts="help")
        if self.action == "confirm":
            proposed = dict(to=A, parts=[dict(type="text", text="approved")])
            decision = await tool(self.b, replace(ctx, call="confirm"), "opa_notify",
                                  type="confirm", content="Review", outbound=proposed)
            self.decision = decision
            with self.assertRaises(PermissionError):
                await tool(self.b, replace(ctx, call="bad"), "opa_reply", content="changed")
            if decision["approved"]:
                await tool(self.b, replace(ctx, call="reply"), "opa_reply", content="approved")
            return
        if self.action == "reject":
            raise TaskRejected()
        if self.action == "lost":
            raise ConnectionError()
        if self.action == "silent":
            return
        if self.action == "ask_owner":
            result = await tool(self.b, replace(ctx, call="ask"), "opa_notify",
                                type="ask", content="Which date?")
            self.answer = result["answer"]
        await tool(self.b, replace(ctx, call="reply"), "opa_reply", content="ok",
                   type="ask" if self.action == "ask" else "final")

    async def test_local_rounds_history_and_close(self):
        s = self.b = await self.make(A, B)
        self.action = "ask"
        first = await tool(s, OWNER, to=B, parts="hello", note="private")
        self.assertEqual(first["status"], "needs_input")
        self.assertNotIn("note", self.turns[0][1])
        with self.assertRaises(PermissionError):
            await tool(s, replace(OWNER, session="other"), to=B, parts="x", task=first["task"])
        self.action = "final"
        second = await tool(s, replace(OWNER, call="2"), to=B, parts="yes", task=first["task"])
        self.assertEqual(second["status"], "replied")
        other = await tool(s, replace(OWNER, call="3"), to=B, parts="new")
        self.assertNotEqual(other["task"], first["task"])
        self.assertEqual(len({ctx.session for ctx, _ in self.turns}), 1)
        self.assertEqual(await tool(s, OWNER, to=B, parts="hello", note="private"), first)
        close = replace(OWNER, call="close")
        self.assertEqual(await tool(s, close, "opa_close", to=B), {"closed": True})
        await tool(s, replace(OWNER, call="4"), to=B, parts="again")
        await tool(s, close, "opa_close", to=B)
        self.assertEqual(len(self.closed), 1)
        self.assertNotEqual(self.turns[-1][0].session, self.closed[0])
        page = await tool(s, OWNER, "opa_task", task=first["task"], cursor=1)
        self.assertEqual((page["state"], page["conversation_state"], page["next_cursor"]),
                         ("completed", "closed", 2))

    async def test_peer_retry_lost_reply_and_sync(self):
        a = await self.make(A)
        self.b = await self.make(B)
        a.transport.stale = self.b.transport.drop = True
        result = await tool(a, OWNER, to=B, parts="hello")
        self.assertEqual(result["status"], "pending")
        m1, m2 = a.transport.sent
        self.assertEqual(m1, m2)
        receive = self.peers[B][0]
        self.assertEqual((await receive(m1))["receipt"], "accepted")
        with self.assertRaises(InvalidSignature):
            await receive(dict(m1, parts=[dict(type="text", text="tampered")]))
        self.assertEqual(len(self.turns), 1)
        page = await tool(a, replace(OWNER, session="new"), "opa_task", task=result["task"])
        self.assertTrue(page["terminal"])

    async def test_no_implicit_reply_and_stale_connection(self):
        s = self.b = await self.make(A, B)
        self.action = "silent"
        response = await tool(s, OWNER, to=B, parts="hi")
        self.assertEqual(response["status"], "pending")
        await s.dispatch(dict(type="ready"), Context("gateway", A, "2"))
        await s.dispatch(dict(type="disconnect"), Context("gateway", A, "1"))
        with self.assertRaises(PermissionError):
            await tool(s, OWNER, "opa_task")
        ctx = replace(OWNER, connection="2")
        self.assertEqual((await tool(s, ctx, "opa_task"))["tasks"][0]["state"], "working")
        with self.assertRaises(PermissionError):
            await tool(s, ctx, "opa_reply", content="x")

    async def test_owner_decision(self):
        s = self.b = await self.make(A, B)
        self.action = "ask_owner"
        send = asyncio.create_task(tool(s, OWNER, to=B, parts="hi"))
        web = Context("web", B, "web", role="owner")
        async with asyncio.timeout(1):
            while not (items := await s.dispatch(dict(type="snapshot"), web)):
                await asyncio.sleep(0)
        decision = dict(type="decision", arguments=dict(interaction_id=items[0]["interaction_id"],
                                                       answer="tomorrow"))
        with self.assertRaises(PermissionError):
            await s.dispatch(decision, replace(web, agent=A))
        await s.dispatch(decision, web)
        self.assertEqual((await send)["status"], "replied")
        self.assertEqual(self.answer, "tomorrow")
        with self.assertRaises(PermissionError):
            await s.dispatch(decision, web)

    async def test_unknown_does_not_blindly_retry(self):
        a = await self.make(A)
        self.b = await self.make(B)
        a.transport.drop = True
        for _ in range(2):
            with self.assertRaises(OutcomeUnknown):
                await tool(a, OWNER, to=B, parts="request")
        self.assertEqual(len(a.transport.sent), 1)

    async def test_owner_close_is_scoped(self):
        s = self.b = await self.make(A, B)
        result = await tool(s, OWNER, to=B, parts="hi")
        close = dict(type="close_local", conversation_id=self.turns[0][1]["conversation_id"])
        web = Context("web", A, "web", role="owner")
        with self.assertRaises(PermissionError):
            await s.dispatch(close, web)
        await s.dispatch(close, replace(web, agent=B))
        page = await tool(s, OWNER, "opa_task", task=result["task"])
        self.assertEqual((page["state"], page["conversation_state"]), ("completed", "closed"))

    async def test_empty_close_retry_cannot_select_a_new_conversation(self):
        s = self.b = await self.make(A, B)
        ctx = replace(OWNER, call="empty")
        self.assertEqual(await tool(s, ctx, "opa_close", to=B), {"closed": True})
        self.assertFalse(s.db.rows("inbox"))
        await tool(s, OWNER, to=B, parts="work")
        self.assertEqual(await tool(s, ctx, "opa_close", to=B), {"closed": True})
        self.assertFalse(s.db.rows("inbox")[0]["closed"])
        self.assertFalse(self.closed)

    async def test_session_end_only_closes_this_owner_session(self):
        s = self.b = await self.make(A, B, C)
        other = replace(OWNER, session="other")
        for ctx, target in ((OWNER, B), (replace(OWNER, call="second"), C), (other, B)):
            await tool(s, ctx, to=target, parts="work")
        end = dict(type="session_end")
        with self.assertRaises(PermissionError):
            await s.dispatch(end, OWNER)
        gateway = replace(OWNER, source="gateway")
        self.assertEqual(await s.dispatch(end, gateway), {"closed": True})
        self.assertEqual(await s.dispatch(end, gateway), {"closed": True})
        self.assertEqual(len(self.closed), 2)
        self.assertFalse(s.db.rows("inbox")[-1]["closed"])
        with self.assertRaises(PermissionError):
            await tool(s, replace(OWNER, call="late"), to=B, parts="late")

    async def test_close_interrupts_wait_preserving_history(self):
        self.action = "silent"
        s = self.b = await self.make(A, B, wait_seconds=3)
        pending = asyncio.create_task(tool(s, OWNER, to=B, parts="hello"))
        async with asyncio.timeout(1):
            while not self.turns:
                await asyncio.sleep(0)
        task = self.turns[0][1]["task"]
        await tool(s, replace(OWNER, call="close"), "opa_close", to=B)
        failed = await asyncio.wait_for(pending, 1)
        self.assertEqual(failed, dict(status="failed", error=dict(
            reason="conversation_closed", retryable=False)))
        self.assertEqual(await tool(s, OWNER, to=B, parts="hello"), failed)
        page = await tool(s, OWNER, "opa_task", task=task)
        self.assertEqual((page["state"], page["conversation_state"]), ("working", "closed"))

    async def test_signed_sync_observes_remote_close_and_ends_wait(self):
        self.signed_probes = True
        self.action = "silent"
        a = await self.make(A, wait_seconds=3)
        self.b = await self.make(B)
        pending = asyncio.create_task(tool(a, OWNER, to=B, parts="hello"))
        async with asyncio.timeout(1):
            while not self.turns:
                await asyncio.sleep(0)
        msg = self.turns[0][1]
        await self.b.dispatch(dict(type="close_local", conversation_id=msg["conversation_id"]),
                              Context("web", B, "web", role="owner"))
        page = await tool(a, OWNER, "opa_task", task=msg["task"])
        self.assertEqual((page["state"], page["conversation_state"]), ("working", "closed"))
        self.assertEqual((await asyncio.wait_for(pending, 1))["error"]["reason"], "conversation_closed")

    async def test_close_interrupts_inflight_receipt(self):
        a = await self.make(A, wait_seconds=4)
        self.b = await self.make(B)
        self.action = "silent"
        delivered = asyncio.Event()
        send = a.transport.send

        async def hold_receipt(card, msg):
            result = await send(card, msg)
            if msg["kind"] == "request":
                delivered.set()
                await asyncio.Event().wait()
            return result

        a.transport.send = hold_receipt
        pending = asyncio.create_task(tool(a, OWNER, to=B, parts="work"))
        await asyncio.wait_for(delivered.wait(), 1)
        await tool(a, replace(OWNER, call="close"), "opa_close", to=B)
        self.assertEqual((await asyncio.wait_for(pending, 1))["error"]["reason"], "conversation_closed")
        self.assertEqual((await tool(a, OWNER, to=B, parts="work"))["status"], "failed")
        self.assertEqual(len(a.transport.sent), 2)

    async def test_signed_receipt_and_probe_after_restart(self):
        self.signed_probes = True
        self.action = "silent"
        self.b = await self.make(B)
        with TemporaryDirectory() as root:
            path = Path(root) / "sender.db"
            a = await self.make(A, path=path)
            send = a.transport.send

            async def corrupt(card, msg):
                receipt = await send(card, msg)
                return dict(receipt, task_state="completed")

            a.transport.send = corrupt
            with self.assertRaises(InvalidSignature):
                await tool(a, OWNER, to=B, parts="work")
            task = a.db.rows("out")[0]
            self.assertEqual(task["state"], "submitted")
            await a.stop()
            a = await self.make(A, path=path)
            try:
                result = await tool(a, OWNER, to=B, parts="work")
                self.assertEqual((result["task"], result["status"]), (task["task"], "pending"))
                self.assertEqual(a.db.get("out", [A, task["task"]])["accepted_id"], task["requests"][0]["id"])
                self.assertFalse(a.transport.sent)
            finally:
                await a.stop()

    async def test_receipt_probe_without_events_and_tampering(self):
        self.signed_probes = True
        a = await self.make(A)
        self.b = await self.make(B)
        self.action = "silent"
        a.transport.unknown = True
        with self.assertRaises(OutcomeUnknown) as err:
            await tool(a, OWNER, to=B, parts="work")
        task = err.exception.task
        sync = a.transport.sync
        pages = []

        async def corrupt(card, query):
            page = await sync(card, query)
            pages.append(page)
            return dict(page, state="waiting")

        a.transport.sync = corrupt
        with self.assertRaises(InvalidSignature):
            await tool(a, OWNER, "opa_task", task=task)
        self.assertEqual(a.db.get("out", [A, task])["state"], "submitted")
        async def replay(card, query):
            return pages[0]
        a.transport.sync = replay
        with self.assertRaises(PermissionError):
            await tool(a, OWNER, "opa_task", task=task)
        a.transport.sync = sync
        page = await tool(a, replace(OWNER, session="other"), "opa_task", task=task)
        self.assertEqual((page["state"], page["messages"]), ("working", []))
        self.assertEqual((await tool(a, OWNER, to=B, parts="work"))["status"], "pending")
        self.assertEqual(len(a.transport.sent), 1)

    async def test_lost_receipt_with_offline_directory_keeps_original_identity(self):
        self.signed_probes = True
        self.action = "silent"
        a = await self.make(A)
        self.b = await self.make(B)
        a.transport.unknown = True
        with self.assertRaises(OutcomeUnknown) as first:
            await tool(a, OWNER, to=B, parts="work")
        resolve = self.resolve

        async def offline(*args):
            raise PermissionError("offline")

        self.resolve = offline
        task = first.exception.task
        with self.assertRaises(OutcomeUnknown) as retry:
            await tool(a, OWNER, to=B, parts="work")
        with self.assertRaises(OutcomeUnknown) as query:
            await tool(a, OWNER, "opa_task", task=task)
        for failure in (retry, query):
            self.assertEqual((failure.exception.task, failure.exception.message_id),
                             (task, first.exception.message_id))
        self.resolve = resolve
        self.assertEqual((await tool(a, OWNER, to=B, parts="work"))["status"], "pending")
        self.assertEqual(len(a.transport.sent), 1)

    async def test_continuation_requires_exact_acceptance(self):
        self.signed_probes = True
        a = await self.make(A)
        self.b = await self.make(B)
        self.action = "ask"
        task = (await tool(a, OWNER, to=B, parts="request"))["task"]
        self.action = "silent"
        a.transport.drop = True
        ctx = replace(OWNER, call="follow")
        with self.assertRaises(OutcomeUnknown) as lost:
            await tool(a, ctx, to=B, parts="next", task=task)
        with self.assertRaises(OutcomeUnknown) as check:
            await tool(a, OWNER, "opa_task", task=task)
        self.assertEqual(check.exception.message_id, lost.exception.message_id)
        await self.b._receive(a.transport.sent[-1])
        self.assertEqual((await tool(a, OWNER, "opa_task", task=task))["state"], "working")
        self.assertEqual(len(a.transport.sent), 2)

    async def test_unknown_receipt(self):
        a = await self.make(A)
        self.b = await self.make(B)
        # Neither the receipt nor a signed event reaches the caller before sync.
        a.transport.unknown = self.b.transport.drop = True
        with self.assertRaises(OutcomeUnknown) as caught:
            await tool(a, OWNER, to=B, parts="hi")
        self.assertEqual(caught.exception.message_id, a.transport.sent[0]["id"])
        await asyncio.sleep(0)
        self.assertTrue((await tool(a, OWNER, "opa_task", task=caught.exception.task))["terminal"])

    async def test_concurrent_first_send_and_expiry(self):
        s = self.b = await self.make(A, B)
        results = await asyncio.gather(*(tool(s, replace(OWNER, call=str(i)), to=B, parts="hi")
                                         for i in range(3)))
        self.assertEqual(len({r["task"] for r in results}), 3)
        self.assertEqual(len({ctx.session for ctx, _ in self.turns}), 1)
        self.now += 86400
        await s.dispatch(dict(type="ready"), Context("gateway", B, "1"))
        await tool(s, OWNER, to=B, parts="new")
        self.assertEqual(self.closed, [self.turns[0][0].session])
        self.assertNotEqual(self.closed[0], self.turns[-1][0].session)

    async def test_restart_and_heartbeat(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            s = self.b = await self.make(A, B, path=path)
            self.action = "silent"
            result = await tool(s, OWNER, to=B, parts="work")
            await s.dispatch(dict(type="ready"), Context("gateway", B, "1"))
            await asyncio.sleep(0)
            self.assertEqual(len(self.turns), 1)
            await s.stop()
            self.recovery = "resume"
            s = self.b = await self.make(A, B, path=path)
            try:
                await asyncio.sleep(0)
                self.assertEqual(len(self.turns), 1)
                self.assertEqual(self.resumes[0].request_id, self.turns[0][0].request_id)
                self.assertNotEqual(self.resumes[0].claim, self.turns[0][0].claim)
                page = await tool(s, OWNER, "opa_task", task=result["task"])
                self.assertTrue(page["terminal"])
                ctx = replace(self.turns[0][0], call="reply")
                duplicate = await tool(s, ctx, "opa_reply", content="ok", type="final")
                self.assertEqual(duplicate["receipt"], "duplicate")
            finally:
                await s.stop()

    async def test_one_hop(self):
        s = self.b = await self.make(A, B, C)
        self.action = "forward"
        result = await tool(s, OWNER, to=B, parts="start")
        self.assertEqual(result["status"], "replied")
        self.assertEqual(self.child["status"], "replied")
        self.assertEqual(self.turns[1][1]["origin"], "secretary")
        self.assertEqual(self.turns[1][1]["label"]["forward"], "none")

    async def test_close_before_acceptance(self):
        s = self.b = await self.make(A, B)
        cid = "cnv_1"
        close = s.wire.message(A, B, cid, "close", 1, profile_id="work")
        receive = self.peers[B][0]
        receipt = await receive(close)
        await s.wire.verify(B, receipt, requester=A)
        self.assertNotIn("task_state", receipt)
        request = s.wire.message(A, B, cid, "request", 1, profile_id="work", task="tsk_1", origin="owner",
                                 task_deadline=close["valid_until"], parts=[dict(type="text", text="hi")])
        with self.assertRaises(PermissionError):
            await receive(request)
        self.assertFalse(self.turns)

    async def test_committed_queue_survives_crash_before_claim(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.db"
            s = self.b = await self.make(A, B, path=path)
            s._schedule = lambda rel: None  # crash window between commit and scheduling
            response = await tool(s, OWNER, to=B, parts="work")
            self.assertEqual(s.db.rows("turn")[0]["status"], "queued")
            self.assertFalse(self.turns)
            await s.stop()
            s = self.b = await self.make(A, B, path=path)
            try:
                await asyncio.sleep(0)
                self.assertFalse(self.probes)
                self.assertEqual(len(self.turns), 1)
                self.assertEqual(s.db.rows("turn")[0]["status"], "finished")
                self.assertTrue((await tool(s, OWNER, "opa_task", task=response["task"]))["terminal"])
            finally:
                await s.stop()

    async def test_unknown_execution_is_not_replayed(self):
        self.action = "lost"
        s = self.b = await self.make(A, B)
        response = await tool(s, OWNER, to=B, parts="work")
        await s.dispatch(dict(type="ready"), Context("gateway", B, "2"))
        await asyncio.sleep(0)
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(self.probes[-1]["status"], "unknown")
        self.assertEqual(s.db.get("in", response["task"])["state"], "working")
        self.recovery, self.action = "not_started", "final"
        await s.dispatch(dict(type="ready"), Context("gateway", B, "2"))
        await asyncio.sleep(0)
        self.assertEqual(len(self.turns), 2)
        self.assertEqual(self.turns[0][1], self.turns[1][1])
        self.assertEqual(s.db.rows("turn")[0]["attempts"], 2)
        self.assertEqual(s.db.get("in", response["task"])["state"], "completed")

    async def test_stale_claim_and_duplicate_completion(self):
        s = self.b = await self.make(A, B)
        self.action = "silent"
        response = await tool(s, OWNER, to=B, parts="work")
        old = self.turns[0][0]
        self.recovery = "not_started"
        await s.dispatch(dict(type="ready"), Context("gateway", B, "2"))
        await asyncio.sleep(0)
        with self.assertRaises(PermissionError):
            await tool(s, replace(old, connection="2", call="late"), "opa_reply", content="late")
        ctx = replace(self.turns[-1][0], call="final")
        self.assertEqual((await tool(s, ctx, "opa_reply", content="yes"))["receipt"], "accepted")
        self.assertEqual((await tool(s, ctx, "opa_reply", content="yes"))["receipt"], "duplicate")
        with self.assertRaises(ValueError):
            await tool(s, ctx, "opa_reply", content="changed")
        self.assertEqual(len(s.db.get("in", response["task"])["events"]), 1)

    async def test_task_deadline_while_awaiting_input(self):
        s = self.b = await self.make(A, B, task_seconds=20)
        self.action = "ask"
        first = await tool(s, OWNER, to=B, parts="help")
        self.now += 10
        second = await tool(s, replace(OWNER, call="2"), to=B, parts="more", task=first["task"])
        self.assertEqual(self.turns[0][1]["task_deadline"], self.turns[1][1]["task_deadline"])
        self.now += 10
        for _ in range(2):
            await s.dispatch(dict(type="ready"), Context("gateway", B, "1"))
        page = await tool(s, OWNER, "opa_task", task=second["task"])
        self.assertEqual((page["state"], page["next_cursor"], page["conversation_state"]),
                         ("failed", 3, "open"))
        self.assertEqual(page["messages"][-1]["message"]["kind"], "event")
        self.action = "final"
        await tool(s, replace(OWNER, call="new"), to=B, parts="new")
        self.assertEqual(self.turns[0][0].session, self.turns[-1][0].session)

    async def test_waiting_and_independent_owner_deadline(self):
        s = self.b = await self.make(A, B, task_seconds=100, owner_seconds=10)
        self.action = "ask_owner"
        response = await tool(s, OWNER, to=B, parts="work")
        web = Context("web", B, "web", role="owner")
        item, = await s.dispatch(dict(type="snapshot"), web)
        page = await tool(s, OWNER, "opa_task", task=response["task"])
        self.assertEqual(page["state"], "waiting")
        self.now += 10
        with self.assertRaises(PermissionError):
            await s.dispatch(dict(type="decision", arguments=dict(
                interaction_id=item["interaction_id"], answer="late")), web)
        await s.dispatch(dict(type="ready"), Context("gateway", B, "1"))
        self.assertEqual(await s.dispatch(dict(type="snapshot"), web), [])
        self.assertEqual(s.db.rows("pending")[0]["state"], "expired")
        self.assertEqual(s.db.get("in", response["task"])["state"], "failed")
        self.assertEqual(s.db.rows("turn")[0]["status"], "finished")

    async def test_rejection_is_terminal(self):
        s = self.b = await self.make(A, B)
        self.action = "reject"
        result = await tool(s, OWNER, to=B, parts="work")
        self.assertEqual(result["error"]["reason"], "declined")
        task, = s.db.rows("in")
        self.assertEqual(task["state"], "rejected")
        self.assertEqual(task["events"][0]["outcome"], "rejected")
        with self.assertRaises(PermissionError):
            await tool(s, replace(self.turns[0][0], call="late"), "opa_reply", content="late")

    async def test_close_with_pending_owner_preserves_state(self):
        s = self.b = await self.make(A, B, owner_seconds=5)
        self.action = "ask_owner"
        result = await tool(s, OWNER, to=B, parts="work")
        await tool(s, replace(OWNER, call="stop"), "opa_close", to=B)
        self.now += 10000
        await s.dispatch(dict(type="ready"), Context("gateway", B, "1"))
        self.assertEqual(s.db.rows("pending")[0]["state"], "withdrawn")
        self.assertEqual(s.db.rows("turn")[0]["status"], "stopped")
        replay = await tool(s, OWNER, to=B, parts="work")
        self.assertEqual(replay["error"]["reason"], "conversation_closed")
        page = await tool(s, OWNER, "opa_task", task=result["task"])
        self.assertEqual((page["state"], page["conversation_state"]), ("waiting", "closed"))

    async def test_due_timer_does_not_wait_for_heartbeat_or_host(self):
        s = self.b = await self.make(A, B, clock=time.time, task_seconds=0.35,
                                     owner_seconds=20, heartbeat_seconds=60)
        self.action = "ask_owner"
        result = await tool(s, OWNER, to=B, parts="work")
        self.assertEqual(result["status"], "pending")
        async with asyncio.timeout(3):
            while s.db.get("in", result["task"])["state"] != "failed":
                await asyncio.sleep(0.02)
        self.assertEqual(s.db.rows("pending")[0]["state"], "withdrawn")
        self.assertEqual(s.db.rows("in")[0]["events"][0]["reason_code"], "timeout")
        self.action = "final"
        result = await tool(s, replace(OWNER, call="next"), to=B, parts="new")
        self.assertEqual(result["status"], "replied")

    async def test_restart_at_owner_wait_restores_original_call(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "wait.db"
            s = self.b = await self.make(A, B, path=path)
            self.action = "ask_owner"
            result = await tool(s, OWNER, to=B, parts="work")
            item, = s.db.rows("pending")
            await s.stop()
            self.recovery = "resume"
            s = self.b = await self.make(A, B, path=path)
            try:
                await asyncio.sleep(0)
                self.assertFalse(self.probes)
                self.assertEqual(s.db.rows("pending"), [item])
                decision = dict(type="decision", arguments=dict(
                    interaction_id=item["interaction_id"], answer="tomorrow"))
                web = Context("web", B, "web", role="owner")
                await s.dispatch(decision, web)
                await asyncio.sleep(0)
                self.assertEqual(self.answer, "tomorrow")
                status = await s.dispatch(dict(type="delivery_status", arguments=dict(
                    interaction_id=item["interaction_id"])), web)
                self.assertEqual(status["delivery"], "delivered")
                self.assertEqual(self.probes[0]["interaction"], item["interaction_id"])
                self.assertEqual(len(self.resumes), 1)
                self.assertEqual(len(self.turns), 1)
                self.assertEqual(s.db.get("in", result["task"])["state"], "completed")
                with self.assertRaises(PermissionError):
                    await s.dispatch(decision, web)
            finally:
                await s.stop()

    async def test_abrupt_restart_does_not_requeue_ambiguous_decision(self):
        self.action = "ask_owner"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dispatch.db"
            s = self.b = await self.make(A, B, path=path)
            await tool(s, OWNER, to=B, parts="work")
            item, = s.db.rows("pending")
            interaction = item["interaction_id"]
            web = Context("web", B, "web", role="owner")
            await s.dispatch(dict(type="decision", arguments=dict(
                interaction_id=interaction, answer="tomorrow")), web)
            with s.db.transaction():
                self.assertTrue(s.db.delivery(interaction, "queued", "dispatching"))
            await s.stop()
            s = self.b = await self.make(A, B, path=path)
            try:
                status = await s.dispatch(dict(type="delivery_status", arguments=dict(
                    interaction_id=interaction)), web)
                self.assertEqual(status["delivery"], "unknown")
                with s.db.transaction():
                    self.assertFalse(s.db.delivery(interaction, "queued", "dispatching"))
                await asyncio.sleep(0)
                self.assertFalse(self.resumes)
                self.assertEqual(len(self.turns), 1)
            finally:
                await s.stop()

    async def test_rolled_back_acceptance_does_not_schedule(self):
        s = self.b = await self.make(A, B)
        write = s.db.put

        def fail_receipt(category, key, body):
            if category == "received":
                raise RuntimeError("simulated disk failure")
            write(category, key, body)

        s.db.put = fail_receipt
        with self.assertRaisesRegex(RuntimeError, "disk failure"):
            await tool(s, OWNER, to=B, parts="work")
        s.db.put = write
        for category in ("inbox", "in", "turn", "received"):
            self.assertFalse(s.db.rows(category))
        self.assertFalse(self.turns)
        msg = s.db.rows("out")[0]["requests"][0]
        receive = self.peers[B][0]
        self.assertEqual(await receive(msg), await receive(msg))
        await asyncio.sleep(0)
        self.assertEqual(len(self.turns), 1)

    async def test_legacy_working_task_is_unknown_after_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "old.db"
            s = self.b = await self.make(A, B, path=path, task_seconds=15)
            self.action = "silent"
            result = await tool(s, OWNER, to=B, parts="work")
            with s.db.transaction():
                s.db.db.execute("DELETE FROM opa_ledger WHERE category='turn'")
            await s.stop()
            self.now += 12
            s = self.b = await self.make(A, B, path=path, task_seconds=3600)
            try:
                await asyncio.sleep(0)
                self.assertEqual(self.probes[0]["status"], "unknown")
                self.assertEqual(len(self.turns), 1)
                self.now += 3
                page = await tool(s, OWNER, "opa_task", task=result["task"])
                self.assertEqual(page["state"], "failed")
                self.assertEqual(len(self.turns), 1)
            finally:
                await s.stop()

    async def test_disclosure_approval_binds_exact_message(self):
        s = self.b = await self.make(A, B)
        self.action = "confirm"
        job = asyncio.create_task(tool(s, OWNER, to=B, parts="work"))
        web = Context("web", B, "web", role="owner")
        async with asyncio.timeout(2):
            while not (items := await s.dispatch(dict(type="snapshot"), web)):
                await asyncio.sleep(0)
        interaction = items[0]["interaction_id"]
        args = dict(interaction_id=interaction, decision="approve")
        with self.assertRaises(PermissionError):
            await s.dispatch(dict(type="decision", arguments=dict(args, scope="session")), web)
        await s.dispatch(dict(type="decision", arguments=args), web)
        result = await job
        self.assertEqual(result["status"], "replied")
        msg = s.db.get("in", result["task"])["events"][0]
        self.assertEqual(msg["approval"]["id"], interaction)
        self.assertEqual(s.db.get("pending", interaction)["consumed_by"], msg["id"])
        changed = dict(msg, parts=[dict(type="text", text="other")])
        del changed["sig"]
        with self.assertRaises(PermissionError):
            await s.wire.verify_message(s.wire.sign(B, changed), A)

    async def test_disclosure_reply_to_secretary_binds_source_profile(self):
        s = self.b = await self.make(A, B, C, wait_seconds=3)
        self.action = "forward"
        s.host.authorize = lambda ctx, *args: "confirm" if ctx.agent == C else True
        job = asyncio.create_task(tool(s, OWNER, to=B, profile_id="budget", parts="start"))
        web = Context("web", C, "web", role="owner")
        async with asyncio.timeout(2):
            while not (items := await s.dispatch(dict(type="snapshot"), web)):
                await asyncio.sleep(0)
        item, = items
        self.assertEqual((item["outbound"]["to"], item["outbound"]["profile_id"]), (B, "budget"))
        await s.dispatch(dict(type="decision", arguments=dict(
            interaction_id=item["interaction_id"], decision="approve")), web)
        self.assertEqual((await job)["status"], "replied")
        self.assertEqual(self.child["status"], "replied")
        self.assertTrue(s.db.get("pending", item["interaction_id"])["consumed_by"])

    async def test_policy_prompts_and_rechecks_before_disclosure(self):
        for revoked in (False, True):
            s = self.b = await self.make(A, B, wait_seconds=2)
            decisions = iter(["confirm", False if revoked else "confirm"])
            s.host.authorize = lambda *args: next(decisions)
            job = asyncio.create_task(tool(s, OWNER, to=B, parts="work"))
            web = Context("web", B, "web", role="owner")
            async with asyncio.timeout(1):
                while not (items := await s.dispatch(dict(type="snapshot"), web)):
                    await asyncio.sleep(0)
            self.assertEqual(items[0]["outbound"]["to"], A)
            args = dict(interaction_id=items[0]["interaction_id"], decision="approve")
            await s.dispatch(dict(type="decision", arguments=args), web)
            result = await job
            self.assertEqual(result["status"], "failed" if revoked else "replied")
            self.assertEqual("consumed_by" in s.db.rows("pending")[0], not revoked)
            await s.stop()

    async def test_local_history_uses_original_identity_after_card_hidden(self):
        s = self.b = await self.make(A, B)
        first = await tool(s, OWNER, to=B, parts="work")
        async def hidden(*args):
            raise PermissionError("invisible")
        self.resolve = hidden
        detail = await tool(s, replace(OWNER, session="other"), "opa_task", task=first["task"])
        self.assertTrue(detail["terminal"])
        with self.assertRaises(PermissionError):
            await tool(s, replace(OWNER, agent=B), "opa_task", task=first["task"])
        with self.assertRaises(PermissionError):
            await tool(s, replace(OWNER, call="new"), to=B, parts="new")
        await tool(s, replace(OWNER, call="close"), "opa_close", to=B)

    async def test_sync_refreshes_only_on_definite_non_delivery(self):
        a = await self.make(A)
        self.b = await self.make(B)
        result = await tool(a, OWNER, to=B, parts="work")
        first = a.transport.sent[0]
        routes = []
        sync = a.transport.sync

        async def route(agent, target, cid):
            self.assertEqual((agent, target, cid), (A, B, first["conversation_id"]))
            routes.append(cid)
            return dict(agent_id=target, gateway_id=len(routes))

        async def stale(card, query):
            if card["gateway_id"] == 1:
                raise NotDelivered()
            return await sync(card, query)

        self.resolve_route = route
        a.transport.sync = stale
        with self.assertRaises(PermissionError):
            await tool(a, replace(OWNER, session="other", call="continue"),
                       to=B, task=result["task"], parts="more")
        self.assertFalse(routes)
        page = await tool(a, OWNER, "opa_task", task=result["task"])
        self.assertEqual((len(routes), page["state"]), (2, "completed"))

        async def uncertain(card, query):
            raise ConnectionError()

        a.transport.sync = uncertain
        with self.assertRaises(ConnectionError):
            await tool(a, OWNER, "opa_task", task=result["task"])
        self.assertEqual(len(routes), 3)
        self.assertEqual(len(a.transport.sent), 1)

    async def test_verified_event_completes_send_before_receipt(self):
        a = await self.make(A, wait_seconds=3)
        self.b = await self.make(B)
        original = a.transport.send

        async def lost_receipt(card, message):
            await original(card, message)
            await asyncio.Event().wait()

        a.transport.send = lost_receipt
        result = await asyncio.wait_for(tool(a, OWNER, to=B, parts="work"), 1)
        self.assertEqual(result["status"], "replied")
        self.assertEqual(await tool(a, OWNER, to=B, parts="work"), result)
        self.assertEqual(len(a.transport.sent), 1)
        self.assertFalse(a.waiters)

    async def test_policy_revocation_withdraws_wait_and_closes_context(self):
        s = self.b = await self.make(A, B)
        self.action = "ask_owner"
        await tool(s, OWNER, to=B, parts="work")
        web = Context("web", B, "web", role="owner")
        item, = await s.dispatch(dict(type="snapshot"), web)
        s.profiles[B]["work"]["generation"] += 1
        self.assertEqual(await s.dispatch(dict(type="snapshot"), web), [])
        self.assertEqual(s.db.get("pending", item["interaction_id"])["state"], "withdrawn")
        self.assertTrue(s.db.get("inbox", item["cid"])["closed"])
        with self.assertRaises(PermissionError):
            await s.dispatch(dict(type="decision", arguments=dict(
                interaction_id=item["interaction_id"], answer="late")), web)

    async def test_secretary_target_profile_applies_to_find_and_direct_send(self):
        s = self.b = await self.make(A, B, C)
        self.action = "silent"
        await tool(s, OWNER, to=B, parts="work")
        ctx = replace(self.turns[0][0], targets=((C, "budget"),), call="find")

        async def find(sender, args, targets):
            return dict(cards=[dict(agent_id=C, profile_id=p) for p in ("work", "budget")])
        self.find = find
        page = await tool(s, ctx, "opa_find", intent="report")
        self.assertEqual(page, dict(cards=[dict(agent_id=C, profile_id="budget")]))
        denied = await tool(s, replace(ctx, call="denied"), to=C, parts="work")
        self.assertEqual(denied, dict(status="failed", error=dict(reason="not_permitted", retryable=False)))
        with self.assertRaises(PermissionError):
            await tool(s, replace(ctx, call="confirm"), "opa_notify", type="confirm", content="review",
                       outbound=dict(to=C, parts=[dict(type="text", text="work")]))
        self.assertFalse(s.db.rows("pending"))
        self.action = "final"
        result = await tool(s, replace(ctx, call="ok"), to=C, profile_id="budget", parts="work")
        self.assertEqual(result["status"], "replied")

    async def test_fanout_atomic_retry_and_inline_delivery(self):
        s = self.b = await self.make(A, B, C, limits={"fanout": 1})
        calls = []

        async def run(ctx, msg):
            if ctx.agent == B:
                async def forward(key):
                    return await tool(s, replace(ctx, call=key, targets=(C,)), to=C, parts="child")
                results = await asyncio.gather(forward("one"), forward("two"), return_exceptions=True)
                calls.extend(results)
                calls.append(await forward("one"))
            await tool(s, replace(ctx, call="reply"), "opa_reply", content="ok")
        s.host.run = run
        await tool(s, OWNER, to=B, parts="parent")
        self.assertEqual(calls[0], calls[2])
        self.assertIsInstance(calls[1], PermissionError)
        self.assertEqual(len(s.db.rows("out")), 2)
        self.assertEqual(s.db.rows("child")[0]["state"], "inline")

    async def test_late_child_sync_after_restart_only_once(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "b.db"
            a = await self.make(A)
            c = await self.make(C)
            b = await self.make(B, path=path, wait_seconds=.04)
            callbacks = []
            self.action = "silent"

            async def forward(ctx, msg):
                callbacks.append(ctx)
                await tool(b, replace(ctx, call="child", targets=(C,)), to=C, parts="child")

            b.host.run = forward
            result = await tool(a, OWNER, to=B, parts="question")
            self.assertEqual(result["status"], "pending")
            # A pending response is not evidence that B has parked its parent.
            async with asyncio.timeout(2):
                while not any(t.get("parked") for t in b.db.rows("turn")) or not self.turns:
                    await asyncio.sleep(.01)
            await b.stop()
            c.transport.drop = True
            await tool(c, replace(self.turns[0][0], call="answer"), "opa_reply", content="done")
            b = await self.make(B, path=path)
            try:
                async def resume(ctx, event):
                    callbacks.append(ctx)
                    self.assertEqual(event["parts"][0]["text"], "done")
                    await tool(b, replace(ctx, call="reply"), "opa_reply", content="ok")
                b.host.followup = resume
                async with asyncio.timeout(2):
                    while b.db.get("in", result["task"])["state"] != "completed":
                        await asyncio.sleep(.01)
                self.assertEqual(callbacks[0].session, callbacks[1].session)
                self.assertNotEqual(callbacks[0].claim, callbacks[1].claim)
                row, = b.db.rows("child")
                self.assertEqual(row["state"], "delivered")
                await b._receive(row["event"])
                await b._tick(B)
                await asyncio.sleep(0)
                self.assertEqual(len(callbacks), 2)
            finally:
                await b.stop()

    async def test_atomic_admission_and_daily_rollover(self):
        s = self.b = await self.make(A, B, C, limits={"per_sender": 1, "concurrent": 2, "daily_tasks": 2})
        self.action = "silent"
        await tool(s, OWNER, to=B, parts="one")
        with self.assertRaisesRegex(PermissionError, "concurrent"):
            await tool(s, replace(OWNER, call="two"), to=B, parts="two")
        await tool(s, replace(OWNER, agent=C), to=B, parts="third")
        await tool(s, replace(OWNER, call="close"), "opa_close", to=B)
        with self.assertRaisesRegex(PermissionError, "daily_tasks"):
            await tool(s, replace(OWNER, call="four"), to=B, parts="four")
        self.now += 86401
        await s._tick(B)
        self.assertEqual((await tool(s, replace(OWNER, call="new"), to=B, parts="new"))["status"], "pending")

    async def test_owner_wait_excluded_and_token_cap_persisted(self):
        s = self.b = await self.make(A, B, limits={"daily_tokens": 10, "active_seconds": 5})
        async def run(ctx, msg):
            self.now += 2
            s.record_usage(ctx, "first", 6)
            s.record_usage(ctx, "first", 6)
            await tool(s, replace(ctx, call="ask"), "opa_notify", type="ask", content="ok?")
            self.now += 1
            s.record_usage(ctx, "second", 4)
        s.host.run = run
        job = asyncio.create_task(tool(s, OWNER, to=B, parts="work"))
        async with asyncio.timeout(1):
            while not s.db.rows("pending"):
                await asyncio.sleep(0)
        item, = s.db.rows("pending")
        self.now += 100
        await s.dispatch(dict(type="decision", arguments=dict(interaction_id=item["interaction_id"], answer="ok")),
                         Context("web", B, "web", role="owner"))
        self.assertEqual((await job)["status"], "failed")
        usage, = s.db.rows("usage")
        self.assertEqual((usage["tokens"], usage["active_seconds"]), (10, 3))
        with self.assertRaisesRegex(PermissionError, "tokens"):
            await tool(s, replace(OWNER, call="extra"), to=B, parts="more")

    async def test_late_child_after_parent_close_is_history_only(self):
        s = self.b = await self.make(A, B, C, wait_seconds=.05)
        child = []
        resumed = []
        async def run(ctx, msg):
            if ctx.agent == B:
                await tool(s, replace(ctx, call="child", targets=(C,)), to=C, parts="work")
            else:
                child.append(ctx)
        async def followup(ctx, event):
            resumed.append(event)
        s.host.run, s.host.followup = run, followup
        await tool(s, OWNER, to=B, parts="start")
        await tool(s, replace(OWNER, call="close"), "opa_close", to=B)
        await tool(s, replace(child[0], call="late"), "opa_reply", content="answer")
        await s._tick(B)
        await asyncio.sleep(0)
        self.assertFalse(resumed)
        self.assertEqual(s.db.get("out", [B, child[0].task])["state"], "completed")

    async def test_unreported_inference_survives_hard_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "usage.db"
            s = self.b = await self.make(A, B, path=path, limits={"daily_tokens": 500})
            with s.db.transaction():
                s.db.put("unreported", "claim1", dict(claim="claim1", task="tsk_lost",
                         start=self.now, owner="b@example.org"))
            await s.stop()
            s = self.b = await self.make(A, B, path=path, limits={"daily_tokens": 500})
            try:
                self.assertFalse(s.db.rows("unreported"))
                self.assertTrue(s.db.get("usage", "tsk_lost")["unverified"])
                with self.assertRaisesRegex(PermissionError, "usage unavailable"):
                    await tool(s, OWNER, to=B, parts="check")
                self.assertFalse(self.turns)
            finally:
                await s.stop()

    async def test_metered_task_fails_closed_without_usage(self):
        s = self.b = await self.make(A, B, limits={"daily_tokens": 50})
        result = await tool(s, OWNER, to=B, parts="work")
        self.assertEqual(result["status"], "failed")
        self.assertTrue(s.db.rows("usage")[0]["unverified"])
        with self.assertRaisesRegex(PermissionError, "usage unavailable"):
            await tool(s, replace(OWNER, call="again"), to=B, parts="another")

    async def test_active_budget_cancels_running_host(self):
        s = self.b = await self.make(A, B, clock=time.time, limits={"active_seconds": .06}, wait_seconds=1)
        async def hang(ctx, msg):
            await asyncio.Event().wait()
        s.host.run = hang
        result = await tool(s, OWNER, to=B, parts="slow")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(s.db.rows("in")[0]["events"][0]["parts"][0]["text"], "budget_exceeded")

    async def test_retention_keeps_live_tasks(self):
        s = self.b = await self.make(A, B, retention_seconds=20)
        await tool(s, OWNER, to=B, parts="old")
        await tool(s, replace(OWNER, call="close"), "opa_close", to=B)
        self.now += 86421
        await s._tick(B)
        for category in ("in", "out", "received", "inbox", "turn", "call", "reply_call", "usage", "closed"):
            self.assertEqual(s.db.rows(category), [], category)
        await tool(s, replace(OWNER, call="new"), to=B, parts="new")
        self.now += 50
        await s._tick(B)
        self.assertEqual(len(s.db.rows("in")), 1)

    async def test_standard_empty_page_cannot_prove_uncertain_send(self):
        self.action = "silent"
        a = await self.make(A)
        self.b = await self.make(B)
        a.transport.unknown = True
        with self.assertRaises(OutcomeUnknown) as lost:
            await tool(a, OWNER, to=B, parts="work")
        with self.assertRaises(OutcomeUnknown):
            await tool(a, OWNER, "opa_task", task=lost.exception.task)
        self.assertEqual(a.db.rows("out")[0]["state"], "submitted")
        self.assertEqual(len(a.transport.sent), 1)

    async def test_secretary_origin_profile_is_trusted(self):
        self.action = "forward"
        s = self.b = await self.make(A, B, C, wait_seconds=2)
        await tool(s, OWNER, to=B, profile_id="budget", parts="work")
        child, = [t for t in s.db.rows("out") if t["agent"] == B]
        req = child["requests"][0]
        self.assertEqual((req["from"]["profile_id"], req["profile_id"]), ("budget", "work"))

    async def test_profile_isolation_and_close(self):
        s = self.b = await self.make(A, B)
        self.action = "silent"
        for call, profile in (("a", "work"), ("b", "budget"), ("c", "work")):
            result = await tool(s, replace(OWNER, call=call), to=B, profile_id=profile, parts="work")
            self.assertEqual(result["profile_id"], profile)
        rels = {row["profile_id"]: row for row in s.db.rows("inbox")}
        self.assertEqual(len(s.db.rows("inbox")), 2)
        self.assertNotEqual(rels["work"]["session"], rels["budget"]["session"])
        await tool(s, replace(OWNER, call="close"), "opa_close", to=B, profile_id="work")
        self.assertTrue(s.db.get("inbox", rels["work"]["cid"])["closed"])
        self.assertFalse(s.db.get("inbox", rels["budget"]["cid"])["closed"])

    async def test_profile_substitution_and_policy_change_rejected(self):
        from jsonschema import ValidationError
        s = self.b = await self.make(A, B)
        self.action = "silent"
        with self.assertRaises(ValidationError):
            await s.dispatch(dict(type="tool", tool="opa_send", arguments=dict(to=B, parts="new")), OWNER)
        await tool(s, OWNER, to=B, parts="work")
        row, = s.db.rows("inbox")
        close = s.wire.message(A, B, row["cid"], "close", 1, profile_id="budget")
        with self.assertRaises(PermissionError):
            await s._receive(close)
        self.assertFalse(s.db.get("inbox", row["cid"])["closed"])
        s.profiles[B]["work"]["generation"] += 1
        with self.assertRaises(PermissionError):
            await tool(s, replace(OWNER, call="changed"), to=B, parts="work")
        with self.assertRaises(PermissionError):
            await tool(s, replace(OWNER, call="missing"), to=B, profile_id="unknown", parts="work")

    def test_legacy_host_constructor(self):
        from opa_service.legacy import LegacyOPAService
        from opa_service.service import OPAService
        self.assertIsInstance(OPAService(object(), None, state_store=object()), LegacyOPAService)
        self.assertIsInstance(OPAService(None, None), LegacyOPAService)
        self.assertIsInstance(OPAService(None, None, registry_credentials=object()), LegacyOPAService)
        self.assertIsInstance(OPAService(directory=None, router=None), LegacyOPAService)
        with self.assertRaises(TypeError):
            OPAService(None, None, center=object())

    def test_legacy_disable_does_not_silently_change_service_mode(self):
        from unittest.mock import patch
        with patch.dict("os.environ", OPA_DISABLE_LEGACY="1"):
            with self.assertRaisesRegex(RuntimeError, "Legacy OPA is disabled"):
                OPAService(None, None)


    def test_schema_bundle(self):
        import runpy
        script = Path(__file__).resolve().parents[1] / "scripts/package_contracts.py"
        self.assertEqual(SCHEMA, runpy.run_path(str(script))["schema"]())
