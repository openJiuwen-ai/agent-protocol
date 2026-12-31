"""Owner decisions for secretary client-tool interrupts."""

import asyncio
from base64 import urlsafe_b64encode
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from uuid import uuid4


def canonical_json(value):
    """JCS for the supported JSON subset (safe integers and no floats)."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda key: key.encode("utf-16-be"))
        return "{" + ",".join(f"{canonical_json(key)}:{canonical_json(value[key])}" for key in keys) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(canonical_json, value)) + "]"
    if value is None or type(value) in (bool, str) or (type(value) is int and abs(value) < 2**53):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    raise ValueError("Unsupported value in confirmation subject")


@dataclass
class PendingConfirmation:
    card: dict
    future: asyncio.Future
    deadline: float
    reply: object


class Confirmations:
    def __init__(self, publish, signing_key, key_id, *, timeout=4 * 3600, state_store=None):
        self.publish = publish
        self.signing_key = signing_key
        self.key_id = key_id
        self.timeout = timeout
        self.state_store = state_store
        self.pending = {}

    async def request(self, task_id, task, arguments, reply=None, on_pending=None):
        purpose = arguments.get("purpose")
        field = {"action": "action", "reply": "content"}.get(purpose) if isinstance(purpose, str) else None
        summary = arguments.get("summary")
        if (not field or not isinstance(summary, str) or not summary.strip()
                or not arguments.keys() <= {"purpose", "summary", field, "subject_digest"}
                or field not in arguments):
            raise ValueError("Invalid opa_notify arguments")
        value = deepcopy(arguments[field])
        if purpose == "action":
            if (not isinstance(value, dict) or value.keys() != {"tool", "params"}
                    or not isinstance(value["tool"], str) or not value["tool"].strip()
                    or not isinstance(value["params"], dict)):
                raise ValueError("Invalid confirmation action")
        elif (not isinstance(value, list) or not value or not all(
            isinstance(part, dict) and part.keys() == {"type", "text"}
            and part["type"] == "text" and isinstance(part["text"], str) and part["text"].strip()
            for part in value
        ) or reply is None):
            raise ValueError("Confirmed reply requires text parts and a task reply route")

        subject = {"purpose": purpose, "task": task_id, "action" if purpose == "action" else "parts": value}
        digest = "sha256:" + sha256(canonical_json(subject).encode()).hexdigest()
        if "subject_digest" in arguments and arguments["subject_digest"] != digest:
            raise ValueError("Confirmation subject digest mismatch")
        request_id = "cfm_" + uuid4().hex
        loop = asyncio.get_running_loop()
        requester = task.requester or task.owner
        card = {
            "id": request_id, "task": task_id, "owner": task.target, "confirmers": [task.target],
            "purpose": purpose, "summary": summary, field: value,
            "requester": {"owner": requester, "display_name": requester},
            "subject_digest": digest,
            "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=self.timeout)).isoformat(),
        }
        item = PendingConfirmation(card, loop.create_future(), loop.time() + self.timeout, reply)
        if self.state_store is not None:
            self.state_store.save_confirmation(card)
        self.pending[request_id] = item
        try:
            if on_pending is not None:
                on_pending()
            async with asyncio.timeout_at(item.deadline):
                await self.publish(task.target, "opa.confirm.card", {"request": deepcopy(card)})
                return await item.future
        except TimeoutError:
            if self.state_store is not None:
                self.state_store.finish_confirmation(request_id, "expired", {"decision": "expired"})
            return {"decision": "expired"}
        finally:
            self.pending.pop(request_id, None)
            if self.state_store is not None:
                self.state_store.finish_confirmation(request_id, "interrupted")
            await self.publish(task.target, "opa.confirm.withdraw", {"request": request_id})

    async def decide(self, request_id, principal, decision, note, is_active):
        if not isinstance(request_id, str) or decision not in ("approve", "decline"):
            raise ValueError("Invalid confirmation decision")
        if note is not None and not isinstance(note, str):
            raise ValueError("Invalid confirmation note")
        item = self.pending.get(request_id)
        if item is None or item.future.done() or asyncio.get_running_loop().time() >= item.deadline:
            raise ValueError("Confirmation is unavailable or expired")
        card = item.card
        if principal != card["owner"]:
            raise PermissionError("Only the recipient owner may decide")
        if not is_active(card["task"]):
            raise ValueError("Task is already closed")

        confirmation = {
            "id": request_id, "task": card["task"], "purpose": card["purpose"],
            "decision": decision, "subject_digest": card["subject_digest"],
            "confirmer": principal, "on_behalf_of": card["owner"],
            "at": datetime.now(timezone.utc).isoformat(),
        }
        signature = self.signing_key.sign(canonical_json(confirmation).encode())
        confirmation["sig"] = {"kid": self.key_id, "alg": "EdDSA",
                               "value": urlsafe_b64encode(signature).decode().rstrip("=")}
        if self.state_store is not None and not self.state_store.finish_confirmation(
            request_id, "decided", {"confirmation": confirmation, "note": note},
        ):
            raise ValueError("Confirmation was already decided")
        self.pending.pop(request_id)
        result = {"decision": decision, "note": note}
        try:
            if decision == "approve":
                result.update(confirmation=request_id, subject_digest=card["subject_digest"])
                if card["purpose"] == "reply":
                    async with asyncio.timeout_at(item.deadline):
                        await item.reply(card["task"], deepcopy(card["content"]), confirmation)
                    result["sent"] = True
                else:
                    result["signed_confirmation"] = confirmation
        except BaseException:
            if self.state_store is not None:
                self.state_store.finish_confirmation(request_id, "delivery_failed", expected="decided")
            if not item.future.done():
                item.future.set_result({"decision": "decline", "error": "reply_delivery_failed"})
            raise
        if self.state_store is not None:
            self.state_store.finish_confirmation(request_id, decision, expected="decided")
        if not item.future.done():
            item.future.set_result(result)

    def cancel_task(self, task_id):
        for request_id, item in list(self.pending.items()):
            if item.card["task"] == task_id:
                self.pending.pop(request_id)
                if self.state_store is not None:
                    self.state_store.finish_confirmation(request_id, "task_closed")
                if not item.future.done():
                    item.future.set_result({"decision": "decline", "error": "task_closed"})
