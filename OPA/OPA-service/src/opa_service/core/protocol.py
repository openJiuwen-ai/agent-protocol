"""OPA wire validation, independent of the Gateway SDK."""
import base64
import hashlib
import json
from datetime import datetime, timezone
from importlib.resources import files
from uuid import uuid4


SCHEMA = json.loads(files(__package__).joinpath("contracts.json").read_text("utf8"))
TOOLS = {"opa_send": "SendToolParams", "opa_reply": "ReplyToolParams",
         "opa_close": "CloseToolParams", "opa_task": "TaskToolParams",
         "opa_notify": "NotifyToolParams"}


def validate(name, data):
    from jsonschema import Draft202012Validator, FormatChecker

    schema = {**SCHEMA, "$ref": "#/$defs/" + name}
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)


def uid(prefix):
    return prefix + "_" + uuid4().hex


def timestamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def epoch(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("timezone required")
    return dt.timestamp()


def owner(agent):
    account, domain = agent.split("@")
    member = account.split("/")[0]
    if member in (".", "..") or domain in (".", ".."):
        raise ValueError("invalid address")
    return member + "@" + domain


def parts(value):
    return [{"type": "text", "text": value}] if isinstance(value, str) else value


def check_message(msg, now, *, historical=False):
    validate("Message", msg)
    sender = msg["from"]["agent"]
    if owner(sender) != msg["from"]["owner"] or owner(sender).split("@")[1] != owner(msg["to"]).split("@")[1]:
        raise PermissionError("invalid participants")
    if msg.get("ext") or "on_behalf_of" in msg:
        raise ValueError("unsupported extension or delegation")
    kind = msg["kind"]
    allowed = {
        "request": {"task", "parts", "origin", "task_deadline", "label", "approval"},
        "update": {"task", "parts", "reply_to", "phase", "missing", "approval"},
        "reply": {"task", "parts", "reply_to", "approval"},
        "event": {"task", "parts", "reply_to", "outcome", "reason_code"},
        "close": set(),
    }
    if ("profile_id" in msg["from"]) != (msg.get("origin") == "secretary"):
        raise PermissionError("unexpected or missing source profile")
    common = {"profile_id", "opa", "id", "kind", "conversation_id", "seq", "from", "to",
              "created_at", "valid_until", "sig", "ext"}
    if msg.keys() - common - allowed[kind]:
        raise ValueError("unexpected message fields")
    if kind == "update" and msg["phase"] != "input_required":
        raise ValueError("unsupported progress update")
    created, expires = epoch(msg["created_at"]), epoch(msg["valid_until"])
    if created > now + 3 or expires <= created or (not historical and expires <= now):
        raise ValueError("invalid message lifetime")
    if kind == "request" and epoch(msg["task_deadline"]) <= now:
        raise ValueError("deadline exceeded")
    for part in msg.get("parts", []):
        if part["type"] == "file":
            if "bytes" not in part:
                raise ValueError("external attachments unsupported")
            raw = base64.b64decode(part["bytes"], validate=True)
            if len(raw) != part["size"] or hashlib.sha256(raw).hexdigest() != part["sha256"]:
                raise ValueError("invalid attachment")


class Protocol:
    def __init__(self, keys, center, clock):
        import rfc8785

        self.canonical = rfc8785.dumps
        self.keys, self.center, self.clock = keys, center, clock

    def signing_input(self, body, kid):
        codec = getattr(self.center, "codec", None)
        if codec:
            return codec.signing_input(body, dict(alg="EdDSA", kid=kid))
        return self.canonical(body)

    def sign(self, agent, body):
        identity = getattr(self.center, "signing_identity", None)
        kid, key = identity(agent) if identity else self.keys[agent]
        signature = base64.urlsafe_b64encode(key.sign(self.signing_input(body, kid))).decode().rstrip("=")
        return {**body, "sig": {"kid": kid, "alg": "EdDSA", "value": signature}}

    async def verify(self, agent, body, *, requester, historical=False):
        unsigned = body.copy()
        sig = unsigned.pop("sig")
        validate("Signature", sig)
        key = await self.center.public_key(agent, sig["kid"], requester=requester, historical=historical)
        key.verify(base64.urlsafe_b64decode(sig["value"] + "=="), self.signing_input(unsigned, sig["kid"]))

    def request_digest(self, message):
        """Commit to the entire original request, including its approval and signature."""
        return "sha256:" + hashlib.sha256(self.canonical(message)).hexdigest()

    def subject_digest(self, message):
        subject = {k: v for k, v in message.items() if k not in ("approval", "sig")}
        return "sha256:" + hashlib.sha256(self.canonical(subject)).hexdigest()

    def approved(self, message, item):
        sender = message["from"]["agent"]
        body = {k: v for k, v in message.items() if k != "sig"}
        proof = dict(typ="opa-approval", id=item["interaction_id"],
                     purpose="outbound" if message["kind"] == "request" else "reply",
                     subject_digest=self.subject_digest(body), confirmer=owner(sender),
                     on_behalf_of=owner(sender), at=item["decided_at"])
        body["approval"] = self.sign(sender, proof)
        signed = self.sign(sender, body)
        check_message(signed, self.clock())
        return signed

    async def verify_message(self, message, requester, *, historical=False):
        check_message(message, self.clock(), historical=historical)
        sender = message["from"]["agent"]
        await self.verify(sender, message, requester=requester, historical=historical)
        if "approval" in message:
            proof = message["approval"]
            expected = "outbound" if message["kind"] == "request" else "reply"
            if (proof["purpose"] != expected or proof["confirmer"] != owner(sender)
                    or proof["on_behalf_of"] != owner(sender)
                    or epoch(proof["at"]) > epoch(message["created_at"]) + 3
                    or proof["subject_digest"] != self.subject_digest(message)):
                raise PermissionError("approval mismatch")
            await self.verify(sender, proof, requester=requester, historical=historical)

    def message(self, sender, target, conversation, kind, seq, **fields):
        now = self.clock()
        body = dict(opa="2.0", id=uid("msg"), kind=kind, conversation_id=conversation,
                    seq=seq, to=target, created_at=timestamp(now),
                    valid_until=timestamp(now + 300))
        body["from"] = dict(agent=sender, owner=owner(sender))
        if source := fields.pop("source_profile", None):
            body["from"]["profile_id"] = source
        signed = self.sign(sender, {**body, **fields})
        check_message(signed, now)
        return signed
