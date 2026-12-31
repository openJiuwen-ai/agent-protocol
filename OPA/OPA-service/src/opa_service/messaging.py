"""OPA messages over the shared local and peer transport."""

import asyncio
import logging
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from opa_service.communication.errors import RPCError, application_error

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key, load_pem_private_key

from .confirmation import canonical_json
from .relay import RelayRoute
from .task_view import TERMINAL_STATES, text_parts
from .directory import DirectoryUnavailable
from .transport import DEFAULT_WAIT_MS, NotHere, OPATransport, PeerRoute, Undelivered


logger = logging.getLogger(__name__)
RESULT_KINDS = {"reply", "update", "close"}
MAX_CLOCK_SKEW = timedelta(seconds=3)


def _decode(value):
    return urlsafe_b64decode(value + "=" * (-len(value) % 4))


class TaskNotAwaitingInput(ValueError):
    """The caller did not identify a resumable outgoing task."""


class OPAMessaging:
    def __init__(self, directory, delivery, *, node, identities, local_accounts, signing_keys, peers,
                 state_store, transport_config, signer=None, signing_accounts=None):
        self.directory = directory
        self.delivery = delivery
        self.node = node
        self.identities = identities
        self.local_accounts = frozenset(local_accounts)
        self.signing_keys = signing_keys
        self.signer = signer
        self.signing_accounts = frozenset(signing_keys if signing_accounts is None else signing_accounts)
        self.peers = {}
        for account, route in peers.items():
            if not isinstance(route, PeerRoute):
                route = PeerRoute(**route)
            if route.tls_fingerprint:
                route = PeerRoute(route.node, route.endpoint, route.tls_fingerprint.lower())
            self.peers[account] = route
        self._peer_nodes_by_fingerprint = {}
        for route in self.peers.values():
            if route.tls_fingerprint:
                previous = self._peer_nodes_by_fingerprint.setdefault(route.tls_fingerprint, route.node)
                if previous != route.node:
                    raise ValueError("A peer certificate fingerprint identifies multiple nodes")
        self.transport = OPATransport(config=transport_config, handler=self)
        self._local_origin = ContextVar("opa_local_origin")
        self._pushes = set()
        self.state_store = state_store

    def relay_node(self, account):
        route = self.peers.get(account)
        return route.node if route else f"relay:{account}"

    def _route(self, recipient, sender):
        if recipient in self.local_accounts:
            return PeerRoute(self.node)
        if self.transport.relay:
            return RelayRoute(self.relay_node(recipient), recipient, sender)
        return self.peers.get(recipient)

    async def sign_relay(self, sender, recipient, source, destination, rpc):
        card = await self.directory.find_account(sender)
        if not card:
            raise Undelivered("unknown_sender")
        signed = self._message("relay-rpc", sender, recipient, [], task=rpc["id"], agent=card["identifier"])
        signed["valid_until"] = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
        signed.update(source=source, destination=destination, rpc=rpc)
        self._sign(signed)
        return signed

    def _is_peer(self, account, node):
        if self.transport.relay:
            return self.relay_node(account) == node
        route = self.peers.get(account)
        return route is not None and route.node == node

    async def send(self, principal, target, parts, *, wait_ms=None, session=None, task_id=None):
        sender = self.identities.get(principal)
        if not sender:
            raise PermissionError("OPA sender has no configured account")
        text_parts(parts)
        if not isinstance(target, dict) or not isinstance(target.get("data"), dict):
            raise ValueError("Expected an Agent Card entry from opa_find")
        recipient = target["data"].get("name")
        card = await self.directory.find_account(recipient)
        if not card or card.get("identifier") != target.get("identifier"):
            raise ValueError("OPA target no longer matches the directory")
        if not card["data"].get("supportedInterfaces"):
            raise ValueError("OPA target has no active address")
        local = recipient in self.local_accounts
        route = self._route(recipient, sender)
        if route is None:
            raise Undelivered("unreachable")
        sequence = 1
        if task_id is not None:
            if not isinstance(task_id, str) or not task_id:
                raise ValueError("Invalid OPA task")
            records = self.state_store.member_tasks(principal, task_id, role="requester")
            if not records or records[0]["target"] != recipient or records[0]["state"] != "input_required":
                raise TaskNotAwaitingInput("Use the exact task ID of an outgoing task awaiting input. "
                                           "For a new message, omit task and put the request in parts.")
            sequence += sum(direction == "out" and item["kind"] == "request"
                            for direction, item in self.state_store.task_messages(principal, task_id))
        sender_card = None if local else await self.directory.find_account(sender)
        if not local and not sender_card:
            raise Undelivered("unknown_sender")
        message = self._message("request", sender, recipient, parts,
                                task=task_id or "tsk_" + uuid4().hex,
                                agent=sender_card["identifier"] if sender_card else sender)
        message["seq"] = sequence
        if not local:
            self._sign(message)
        task_body = {"target": recipient, "origin_session": session, "peer_node": route.node,
                     "requester_agent": message["from"]["agent"], "sync_pending": not local}
        owner_channel = getattr(self.delivery, "owner_channel", None)
        if owner_channel:
            channel = owner_channel(principal, session)
            if channel in ("web", "tui"):
                task_body["origin_channel"] = channel
        if task_id is not None and "last_seq_in" in records[0]:
            task_body["last_seq_in"] = records[0]["last_seq_in"]
        self.state_store.reserve_message(principal, "out", message, task=task_body,
                                         expected_task_state="input_required" if task_id else None)
        origin = self._local_origin.set((principal, session))
        try:
            receipt = await self.transport.deliver(message, route, DEFAULT_WAIT_MS if wait_ms is None else wait_ms)
            result = await self._read_receipt(receipt, message, card, local)
            if receipt.get("reply") is not None:
                self._save_result(principal, receipt["reply"], result)
        except (Undelivered, DirectoryUnavailable, ValueError) as exc:
            unknown = exc.outcome_unknown if isinstance(exc, Undelivered) else isinstance(exc, DirectoryUnavailable)
            error = {"error": getattr(exc, "reason", "delivery_failed"), "outcome_unknown": unknown}
            self.state_store.record_receipt(
                principal, "out", message, error,
                task=("submitted" if unknown and not local else "interrupted" if unknown else "failed",
                      {**task_body, "sync_pending": unknown and not local, "result": error}),
                preserve_result=True,
            )
            if unknown and not local:
                await self._watch_task(principal, message["task"], route)
            raise
        finally:
            self._local_origin.reset(origin)
        state = result.get("state", "completed" if result["status"] == "delivered" else "submitted")
        self.state_store.record_receipt(
            principal, "out", message, receipt, task=(state, {**task_body, "result": result}),
            preserve_result=True,
        )
        if not local and result["status"] == "submitted":
            await self._watch_task(principal, message["task"], route)
        return result

    async def _read_receipt(self, receipt, message, card, local):
        if receipt.get("receipt") not in ("accepted", "duplicate"):
            raise Undelivered("invalid_receipt", outcome_unknown=True)
        reply = receipt.get("reply")
        if reply is None:
            return {"status": "submitted", "task": message["task"],
                    "state": (receipt.get("state") or {}).get("status", "submitted")}
        if not local:
            await self._verify(reply)
        return self._reply_result(reply, message, card, local)

    @staticmethod
    def _reply_result(reply, message, card, local):
        sender, recipient = message["from"]["owner"], message["to"]
        expected_agent = recipient if local else card["identifier"]
        if (not isinstance(reply.get("state"), dict) or reply.get("kind") not in RESULT_KINDS
                or type(reply.get("seq")) is not int or reply["seq"] < 1
                or (reply.get("task"), reply.get("reply_to"), reply.get("to"), reply.get("from")) != (
                    message["task"], message["id"], sender, {"owner": recipient, "agent": expected_agent})):
            raise Undelivered("invalid_reply", outcome_unknown=True)
        try:
            content = text_parts(reply["parts"])
        except (KeyError, ValueError, TypeError) as exc:
            raise Undelivered("invalid_reply", outcome_unknown=True) from exc
        if reply["kind"] == "update":
            if reply["state"].get("status") != "input_required":
                raise Undelivered("invalid_reply", outcome_unknown=True)
            return {"status": "delivered", "task": message["task"], "state": "input_required",
                    "question": content, "missing": reply["state"].get("missing", [])}
        if reply["kind"] == "close":
            return {"status": "delivered", "task": message["task"],
                    "state": "completed", "reason": content}
        result = {"status": "delivered", "task": message["task"], "reply": content}
        if "confirmation" in reply:
            result.update(parts=reply["parts"], confirmation=reply["confirmation"])
        return result

    async def authenticate_peer(self, *, tls_fingerprint):
        node = self._peer_nodes_by_fingerprint.get(tls_fingerprint)
        if node is None:
            raise application_error("bad_sender")
        return node

    async def start(self):
        await self.transport.start()
        for principal in self.identities:
            for record in self.state_store.member_tasks(principal, role="requester"):
                route = self._route(record["target"], self.identities[principal])
                if record.get("sync_pending") and route and route.node == record.get("peer_node"):
                    await self._watch_task(principal, record["id"], route)

    async def stop(self):
        pushes = tuple(self._pushes)
        for task in pushes:
            task.cancel()
        await asyncio.gather(*pushes, return_exceptions=True)
        await self.transport.close()

    async def _watch_task(self, principal, task_id, route):
        current, = self.state_store.member_tasks(principal, task_id, role="requester")
        if not current.get("sync_pending"):
            return
        try:
            await self.transport.watch_task_sync(
                local_agent=principal, task={"requester_agent": current["requester_agent"], "id": task_id},
                route=route,
            )
        except Undelivered as exc:
            if exc.reason != "transport_stopped":
                raise

    async def handle_task_sync(self, *, peer_node, task, after_seq):
        for member in self.local_accounts:
            records = self.state_store.member_tasks(member, task["id"], role="receiver")
            if not records:
                continue
            record = records[0]
            if not self._is_peer(record["requester"], peer_node):
                continue
            messages = self.state_store.task_messages(member, task["id"])
            if not any(direction == "in" and message["kind"] == "request"
                       and message["from"] == {"owner": record["requester"], "agent": task["requester_agent"]}
                       for direction, message in messages):
                continue
            replies = sorted(
                (message for direction, message in messages
                 if direction == "out" and message.get("reply_to") and message["kind"] in RESULT_KINDS
                 and message["to"] == record["requester"] and message["seq"] > after_seq),
                key=lambda message: message["seq"],
            )
            return {"messages": replies[:100], "more": len(replies) > 100,
                    "state": {"status": record["state"]}}
        raise application_error("not_found")

    def _sync_record(self, principal, task, node):
        records = self.state_store.member_tasks(principal, task["id"], role="requester")
        if (not records or records[0].get("requester_agent") != task["requester_agent"]
                or records[0].get("peer_node") != node):
            raise application_error("not_found")
        return records[0]

    async def get_sync_progress(self, *, local_agent, task, peer_node):
        record = self._sync_record(local_agent, task, peer_node)
        return {"after_seq": record.get("last_seq_in", 0)}

    async def apply_sync_page(self, *, local_agent, task, peer_node, page):
        self._sync_record(local_agent, task, peer_node)
        for message in page["messages"]:
            if message.get("task") != task["id"] or message.get("to") != self.identities.get(local_agent):
                raise application_error("invalid_message")
            try:
                await self._accept_remote_result(peer_node, message)
            except ValueError as exc:
                raise application_error("invalid_message") from exc
        remote_state = (page.get("state") or {}).get("status")
        if not page["more"] and remote_state in TERMINAL_STATES:
            self.state_store.finish_sync(local_agent, task["id"], remote_state)
        record = self._sync_record(local_agent, task, peer_node)
        return {"after_seq": record.get("last_seq_in", 0),
                "terminal": not record.get("sync_pending", False)}

    def _save_result(self, principal, message, result):
        state = result.get("state", "completed")
        disposition = self.state_store.accept_result(principal, message, result=result, state=state)
        if disposition in ("accepted", "duplicate"):
            return disposition
        raise Undelivered(disposition)

    async def _accept_remote_result(self, peer_node, message):
        try:
            card = await self._verify(message)
        except DirectoryUnavailable as exc:
            raise Undelivered("directory_unavailable", retryable=True) from exc
        sender = message["from"]["owner"]
        if not self._is_peer(sender, peer_node):
            raise Undelivered("bad_sender")
        candidates = []
        for principal, account in self.identities.items():
            if account == message.get("to"):
                records = self.state_store.member_tasks(principal, message["task"], role="requester")
                if records and records[0].get("peer_node") == peer_node and records[0].get("target") == sender:
                    candidates.append((principal, records[0]))
        if len(candidates) != 1:
            raise NotHere() if message.get("to") not in self.identities.values() else Undelivered("unknown_task")
        principal, record = candidates[0]
        original = next((request for direction, request in self.state_store.task_messages(principal, message["task"])
                         if direction == "out" and request["kind"] == "request"
                         and request["id"] == message.get("reply_to")), None)
        if original is None:
            raise Undelivered("invalid_reply")
        result = self._reply_result(message, original, card, False)
        disposition = self._save_result(principal, message, result)
        if disposition == "accepted" and record.get("origin_session"):
            # Route from local task metadata only, never from the peer payload.
            notice = {**result, "origin_channel": record.get("origin_channel")}
            await self.delivery.notify_result(principal, record["origin_session"], notice)
        return {"receipt": disposition, "state": {"status": result.get("state", "completed")}}

    def _push_reply(self, sender, reply):
        route = self._route(sender, reply["from"]["owner"])
        if isinstance(route, RelayRoute) or (route is not None and route.endpoint):
            task = asyncio.create_task(self._deliver_reply(reply, route), name="opa-reverse-delivery")
            self._pushes.add(task)
            task.add_done_callback(self._pushes.discard)

    async def _deliver_reply(self, reply, route):
        try:
            await self.transport.deliver(reply, route, 0)
        except (Undelivered, ValueError):
            logger.info("OPA reverse delivery unavailable for task %s", reply["task"], exc_info=True)

    async def handle_file_get(self, *, peer_node, ref):
        raise RPCError(-32601, "Method not found", {"reason": "method_not_found"})

    async def on_incoming(self, *, source, message, wait_ms, mode="deliver"):
        local = source.via == "local"
        if not local and message.get("kind") in RESULT_KINDS and message.get("reply_to"):
            return await self._accept_remote_result(source.node, message)
        if message.get("kind") not in ("request", "close"):
            raise Undelivered("unsupported_message_kind")
        if not local:
            try:
                await self._verify(message)
                if not self._is_peer(message["from"]["owner"], source.node):
                    raise Undelivered("bad_sender")
            except DirectoryUnavailable as exc:
                raise Undelivered("directory_unavailable") from exc
        recipient = message.get("to")
        sender = message["from"]["owner"]
        if not isinstance(recipient, str) or recipient not in self.local_accounts:
            raise NotHere()
        recipient_card = None
        if not local:
            if recipient not in self.signing_accounts:
                raise Undelivered("recipient_signing_key_unavailable")
            recipient_card = await self.directory.find_account(recipient)
            if not recipient_card:
                raise Undelivered("recipient_not_found")
        fresh, previous = self.state_store.reserve_message(recipient, "in", message)
        if not fresh:
            if "error" in previous:
                reason = previous["error"]
                raise Undelivered(reason, outcome_unknown=reason == "outcome_unknown")
            return {**previous, "receipt": "duplicate"}

        if message["kind"] == "close":
            receipt = await self._receive_close(message, recipient, sender)
            self.state_store.record_receipt(recipient, "in", message, receipt)
            return receipt
        text = text_parts(message.get("parts"))
        principal, session = self._local_origin.get() if local else (sender, None)
        reply = None
        deferred = False

        def on_result(result):
            nonlocal reply
            if result["status"] == "delivered":
                kind = result.get("kind", "reply")
                reply_state = result.get("state", "answered")
                content = result.get({"reply": "reply", "update": "question", "close": "reason"}[kind], "")
                reply = self._message(
                    kind, recipient, sender, result.get("parts", [{"type": "text", "text": content}]),
                    task=message["task"], agent=recipient_card["identifier"] if recipient_card else recipient,
                )
                reply["seq"] += sum(direction == "out" for direction, _ in
                                    self.state_store.task_messages(recipient, message["task"]))
                reply.update(reply_to=message["id"], state={"status": reply_state})
                if kind == "update":
                    reply["state"]["missing"] = result["missing"]
                if "confirmation" in result:
                    reply["confirmation"] = result["confirmation"]
                if not local:
                    self._sign(reply)
                self.state_store.reserve_message(recipient, "out", reply)
                if local:
                    self._save_result(principal, reply, result)
                elif deferred:
                    self._push_reply(sender, reply)
            elif local:
                self.state_store.save_task(principal, message["task"], "requester", "failed", {
                    "target": recipient, "origin_session": session, "peer_node": self.node, "result": result,
                })

        try:
            result = await self.delivery.submit_local(
                sender, recipient, text, principal=principal, session=session,
                wait_ms=wait_ms, task_id=message["task"], on_result=on_result, resume=message["seq"] > 1,
            )
            deferred = result["status"] == "submitted"
        except asyncio.CancelledError:
            deferred = True
            if not local and reply is not None:
                self._push_reply(sender, reply)
            raise
        except ValueError as exc:
            self.state_store.record_receipt(recipient, "in", message, {"error": "invalid_task"})
            raise Undelivered("invalid_task") from exc
        if result["status"] == "undelivered":
            self.state_store.record_receipt(recipient, "in", message, {"error": "agent_unavailable"})
            raise Undelivered("agent_unavailable")
        receipt = {"receipt": "accepted", "state": {"status": result.get("state", "answered")}}
        if reply is not None and result["status"] == "delivered":
            receipt["reply"] = reply
        self.state_store.record_receipt(recipient, "in", message, receipt)
        return receipt

    @staticmethod
    def _message(kind, sender, recipient, parts, *, task, agent):
        now = datetime.now(timezone.utc)
        return {"opa": "1.0", "id": "msg_" + uuid4().hex, "kind": kind, "task": task, "seq": 1,
                "from": {"owner": sender, "agent": agent}, "to": recipient, "parts": parts,
                "created_at": now.isoformat(), "valid_until": (now + timedelta(days=7)).isoformat()}

    async def close(self, principal, task_id, reason):
        record, = self.state_store.member_tasks(principal, task_id, role="requester")
        if record.get("close_started"):
            return {"task": task_id, "state": record["state"]}
        recipient = record["target"]
        sender = self.identities.get(principal)
        if not sender:
            raise PermissionError("OPA sender has no configured account")
        local = recipient in self.local_accounts
        route = self._route(recipient, sender)
        state = "completed" if record["state"] in ("completed", "answered") else "canceled"
        body = {**record, "close_started": True, "close_reason": reason, "sync_pending": False}
        self.state_store.save_task(principal, task_id, "requester", state, body)
        if record.get("sync_pending") and record.get("requester_agent"):
            await self.transport.unwatch_task_sync(
                local_agent=principal, task={"requester_agent": record["requester_agent"], "id": task_id},
                peer_node=record["peer_node"],
            )
        card = None
        if not local and route is not None:
            try:
                card = await self.directory.find_account(sender)
            except DirectoryUnavailable:
                pass
        message = self._message("close", sender, recipient, [{"type": "text", "text": reason}],
                                task=task_id, agent=card["identifier"] if card else sender)
        message["seq"] += sum(direction == "out" for direction, _ in
                              self.state_store.task_messages(principal, task_id))
        message["state"] = {"status": state}
        recorded = False
        try:
            if not local:
                if route is None or card is None:
                    raise Undelivered("unreachable")
                self._sign(message)
            self.state_store.reserve_message(principal, "out", message)
            recorded = True
            receipt = await self.transport.deliver(message, route)
        except (DirectoryUnavailable, Undelivered) as exc:
            receipt = {"error": getattr(exc, "reason", "directory_unavailable"),
                       "outcome_unknown": getattr(exc, "outcome_unknown", False)}
        if recorded:
            self.state_store.record_receipt(principal, "out", message, receipt)
        return {"task": task_id, "state": state, "peer_notified": receipt.get("receipt") in ("accepted", "duplicate")}

    async def _receive_close(self, message, recipient, sender):
        task_id = message["task"]
        records = self.state_store.member_tasks(recipient, task_id, role="receiver")
        if not records or records[0].get("requester") != sender:
            raise Undelivered("unknown_task")
        record = records[0]
        requested = (message.get("state") or {}).get("status")
        if requested not in ("canceled", "completed"):
            raise Undelivered("invalid_message")
        task = self.delivery.service._tasks.get(task_id)
        if task is not None:
            active = task.worker is not None and not task.worker.done()
            idle = task.state == "input_required" and not active
            await self.delivery.service._close(task.owner, task_id)
            if active:
                await asyncio.gather(task.worker, return_exceptions=True)
            elif idle:
                await self.delivery.close_session(task_id, recipient, requested)
        self.state_store.save_task(recipient, task_id, "receiver", requested, record)
        return {"receipt": "accepted", "state": {"status": requested}}

    def _sign(self, message):
        sender = message["from"]["owner"]
        try:
            data = canonical_json(message).encode()
            if self.signer is not None:
                signature = self.signer(sender, data)
            else:
                key = load_pem_private_key(Path(self.signing_keys[sender]).read_bytes(), password=None)
                if not isinstance(key, Ed25519PrivateKey):
                    raise ValueError("OPA signing key must be Ed25519")
                signature = key.sign(data)
        except (KeyError, OSError, ValueError, TypeError) as exc:
            raise Undelivered("signing_key_unavailable") from exc
        message["sig"] = {"kid": sender, "alg": "EdDSA",
                          "value": urlsafe_b64encode(signature).decode().rstrip("=")}

    async def _verify(self, message):
        try:
            now = datetime.now(timezone.utc)
            if (message["opa"] != "1.0" or type(message["seq"]) is not int or message["seq"] < 1
                    or not all(isinstance(message[k], str) and 0 < len(message[k]) <= 128 for k in ("id", "task"))):
                raise ValueError("Invalid message fields")
            created_at = datetime.fromisoformat(message["created_at"])
            valid_until = datetime.fromisoformat(message["valid_until"])
            if created_at >= valid_until:
                raise ValueError("Invalid message validity interval")
            if now - MAX_CLOCK_SKEW > valid_until:
                raise Undelivered("message_expired")
            if created_at > now + MAX_CLOCK_SKEW:
                raise Undelivered("message_from_future")
            sender = message["from"]["owner"]
            card = await self.directory.find_account(sender)
            if (not card or not card["data"].get("supportedInterfaces")
                    or card["identifier"] != message["from"]["agent"]):
                raise ValueError("OPA sender is not online")
            extensions = card["data"].get("capabilities", {}).get("extensions", [])
            public_key = next(ext["params"]["messagePublicKey"] for ext in extensions
                              if ext.get("params", {}).get("messagePublicKey"))
            key = load_der_public_key(_decode(public_key))
            signature = message["sig"]
            if (not isinstance(key, Ed25519PublicKey) or signature["alg"] != "EdDSA"
                    or signature["kid"] != sender):
                raise ValueError("Invalid message signing key")
            key.verify(_decode(signature["value"]),
                       canonical_json({k: v for k, v in message.items() if k != "sig"}).encode())
        except (AttributeError, InvalidSignature, KeyError, TypeError, ValueError, StopIteration) as exc:
            raise Undelivered("bad_signature") from exc
        return card
