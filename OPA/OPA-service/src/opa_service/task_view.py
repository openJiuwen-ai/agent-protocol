"""Tool-visible OPA task state and untrusted message content."""

from datetime import datetime, timezone
from html import escape

TERMINAL_STATES = frozenset({"completed", "failed", "interrupted", "expired", "closed",
                             "canceled", "rejected", "rollback_failed"})


def external_text(text, *, kind, sender, task, confirmed=False):
    header = (f'<opa-external kind="{escape(kind)}" from="{escape(sender)}" '
              f'task="{escape(task)}" confirmed="{str(confirmed).lower()}">')
    return f"{header}\n{escape(text, quote=False)}\n</opa-external>"


def task_summary(record):
    timestamp = record.get("updated_at")
    return {"task": record["id"], "peer": record.get("requester") if record["role"] == "receiver"
            else record.get("target"), "role": record["role"], "state": record["state"],
            "updated_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else None}


def task_message(direction, message):
    confirmed = "confirmation" in message
    parts = message["parts"]
    if direction == "in":
        parts = [{**part, "text": external_text(
            part["text"], kind=message["kind"], sender=message["from"]["owner"],
            task=message["task"], confirmed=confirmed,
        )} if part.get("type") == "text" else part for part in parts]
    return {"kind": message["kind"], "from": message["from"], "parts": parts,
            "confirmed": confirmed, "created_at": message["created_at"],
            **({"state": message["state"]} if "state" in message else {})}


def text_parts(parts):
    if not isinstance(parts, list) or not parts or not all(
        isinstance(part, dict) and part.keys() == {"type", "text"}
        and part["type"] == "text" and isinstance(part["text"], str) for part in parts
    ):
        raise ValueError("OPA send requires text parts")
    text = "\n".join(part["text"] for part in parts)
    if not text.strip() or len(text) > 8000:
        raise ValueError("Invalid OPA message text")
    return text
