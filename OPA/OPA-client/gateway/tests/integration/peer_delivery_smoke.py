# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise Gateway OPA service handlers over real WSS and durable SQLite."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
import json
from pathlib import Path
import sys

from cryptography.fernet import Fernet

from opa_service.messaging import OPAMessaging
from opa_service.state_store import OPAStateStore
from opa_service.communication.errors import RPCError
from opa_service.transport import Undelivered, transport_config
from run_smoke import available_ports, load_tls_fixtures, signing_fixture


class Directory:
    def __init__(self, keys):
        self.cards = {
            account: {"identifier": f"urn:test:{account}", "data": {
                "name": account, "supportedInterfaces": [{"url": f"https://{account}.example/a2a"}],
                "capabilities": {"extensions": [{"params": {"messagePublicKey": key}}]},
            }}
            for account, key in keys.items()
        }

    async def find_account(self, account):
        return self.cards.get(account)


class Delivery:
    def __init__(self, state):
        self.state = state
        self.release = None
        self.workers = []
        self.notified = []
        self.received = []

    async def submit_local(self, sender, recipient, text, *, task_id, on_result, **kwargs):
        self.received.append((task_id, text))
        body = {"requester": sender, "target": recipient}
        self.state.save_task(recipient, task_id, "receiver", "working", body)

        async def reply(release):
            if release:
                await release.wait()
            result = {"status": "delivered", "task": task_id, "reply": f"Reply to {text}"}
            on_result(result)
            self.state.save_task(recipient, task_id, "receiver", "completed", body)
            return result

        if self.release is None:
            return await reply(None)
        self.workers.append(asyncio.create_task(reply(self.release)))
        return {"status": "submitted", "task": task_id, "state": "working"}

    async def notify_result(self, principal, session, result):
        self.notified.append((principal, session, result["task"]))

    async def stop(self):
        for worker in self.workers:
            if not worker.done():
                worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)


async def wait_for(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.02)


async def run(workspace):
    workspace.mkdir(parents=True)
    private, public = signing_fixture(workspace)
    directory = Directory(json.loads(public.read_text(encoding="utf-8")))
    tls = load_tls_fixtures()(workspace / "tls")
    alice_port, bob_port = available_ports(2)
    nodes = {"alice": "gateway-alice", "bob": "gateway-carol"}
    cipher = Fernet(Fernet.generate_key())

    def store(account):
        return OPAStateStore(workspace / f"{account}.sqlite",
                             encrypt=lambda value: cipher.encrypt(json.dumps(value).encode()).decode(),
                             decrypt=lambda value: json.loads(cipher.decrypt(value.encode())),
                             audit_key=b"opa-peer-smoke-audit")

    def setup(account, peer, state, delivery, *, port, peer_port):
        node, peer_node = nodes[account], nodes[peer]
        ca = str(tls.directory / "ca.pem")
        cert = str(tls.directory / f"{node}.pem")
        key = str(tls.directory / f"{node}.key")
        settings = {"peer_ca_file": ca, "peer_cert_file": cert, "peer_key_file": key}
        if port:
            settings["peer_listener"] = {"port": port, "ca_file": ca, "cert_file": cert, "key_file": key}
        route = {"node": peer_node, "tls_fingerprint": tls.fingerprints[peer_node]}
        if peer_port:
            route["endpoint"] = f"wss://127.0.0.1:{peer_port}/opa/peer"
        return OPAMessaging(directory, delivery, node=node, identities={account: account},
                            local_accounts=[account], signing_keys={account: private[account]},
                            peers={peer: route}, state_store=state, transport_config=transport_config(node, settings))

    async def start(stack, messaging):
        await messaging.start()
        stack.push_async_callback(messaging.stop)
        return messaging

    def incoming(state, task):
        return [msg for direction, msg in state.task_messages("alice", task) if direction == "in"]

    bob_state = store("bob")
    alice_state = store("alice")
    bob_delivery, alice_delivery = Delivery(bob_state), Delivery(alice_state)
    async with AsyncExitStack() as stack:
        stack.push_async_callback(bob_delivery.stop)
        bob = await start(stack, setup("bob", "alice", bob_state, bob_delivery, port=bob_port, peer_port=alice_port))
        alice = await start(stack, setup("alice", "bob", alice_state, alice_delivery, port=alice_port, peer_port=bob_port))
        target = await directory.find_account("bob")
        fast = await alice.send("alice", target, [{"type": "text", "text": "fast"}], session="owner")
        assert fast["reply"] == "Reply to fast"
        fast_reply, = incoming(alice_state, fast["task"])
        duplicate = await bob.transport.deliver(fast_reply, bob.peers["alice"], 0)
        assert duplicate["receipt"] == "duplicate" and alice_delivery.notified == []

        def replies_sent():
            return sum(event["event"] == "receive_response" and event["method"] == "opa.deliver"
                       for event in bob.transport._peer.events)

        before_push = replies_sent()
        bob_delivery.release = asyncio.Event()
        slow = await alice.send("alice", target, [{"type": "text", "text": "slow"}], session="owner", wait_ms=0)
        assert slow["status"] == "submitted"
        bob_delivery.release.set()
        await wait_for(lambda: len(alice_delivery.notified) == 1)
        await wait_for(lambda: replies_sent() > before_push)
        slow_reply, = incoming(alice_state, slow["task"])
        task = {"requester_agent": "urn:test:alice", "id": slow["task"]}
        page = await bob.handle_task_sync(peer_node=nodes["alice"], task=task, after_seq=0)
        assert page["messages"] == [slow_reply]
        progress = await alice.apply_sync_page(local_agent="alice", task=task, peer_node=nodes["bob"], page=page)
        assert progress == {"after_seq": 1, "terminal": True}
        assert len(alice_delivery.notified) == 1

        try:
            await bob.handle_task_sync(peer_node="unrelated-node", task=task, after_seq=0)
        except RPCError as exc:
            assert exc.data["reason"] == "not_found"
        else:
            raise AssertionError("Unrelated node read a task")

        original_serve = bob.transport._peer._serve_rpc
        alice.transport._peer.config = replace(alice.transport._peer.config, rpc_grace_s=0.5)
        bob_delivery.release = asyncio.Event()

        async def lose_receipt(peer, raw):
            response = await original_serve(peer, raw)
            if json.loads(raw).get("method") == "opa.deliver":
                await asyncio.sleep(1.0)
            return response

        bob.transport._peer._serve_rpc = lose_receipt
        try:
            await alice.send("alice", target, [{"type": "text", "text": "lost"}], session="owner", wait_ms=0)
        except Undelivered as exc:
            assert exc.outcome_unknown
        else:
            raise AssertionError("Expected a lost receipt")
        lost_task, = [task_id for task_id, text in bob_delivery.received if text == "lost"]
        pending, = alice_state.member_tasks("alice", lost_task, role="requester")
        assert pending["sync_pending"]
        bob_delivery.release.set()
        await wait_for(lambda: len(alice_delivery.notified) == 2)
        assert len(incoming(alice_state, lost_task)) == 1
        assert len([text for _, text in bob_delivery.received if text == "lost"]) == 1
        await alice.stop()

    # Pure client, with both transport and state store reopened before the answer is produced.
    bob_delivery = Delivery(bob_state)
    bob_delivery.release = asyncio.Event()
    async with AsyncExitStack() as stack:
        stack.push_async_callback(bob_delivery.stop)
        bob = await start(stack, setup("bob", "alice", bob_state, bob_delivery, port=bob_port, peer_port=None))
        alice = await start(stack, setup("alice", "bob", alice_state, alice_delivery, port=None, peer_port=bob_port))
        pending = await alice.send("alice", target, [{"type": "text", "text": "recover"}], session="owner", wait_ms=0)
        await alice.stop()
        recovered = store("alice")
        recovered.recover()
        record, = recovered.member_tasks("alice", pending["task"], role="requester")
        assert record["state"] == "working" and record["sync_pending"]
        restarted_delivery = Delivery(recovered)
        await start(stack, setup("alice", "bob", recovered, restarted_delivery, port=None, peer_port=bob_port))
        bob_delivery.release.set()
        await wait_for(lambda: len(restarted_delivery.notified) == 1)
        reply, = incoming(recovered, pending["task"])
        assert reply["parts"][0]["text"] == "Reply to recover"
        record, = recovered.member_tasks("alice", pending["task"], role="requester")
        assert record["state"] == "completed" and record["last_seq_in"] == 1 and not record["sync_pending"]
        assert len(bob_delivery.received) == 1
    print("PASS [peer async]: fast receipt; reverse push; lost receipt; durable pure-client sync; result deduplication")


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
