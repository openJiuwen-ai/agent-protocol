"""Narrow a resource-enabled secretary's model window to verified task segments."""
import re
from copy import deepcopy

MARK = re.compile(r"\[opa-segment:([0-9a-f]{64})\]")


def _attachment(message):
    metadata = getattr(message, "metadata", None) or {}
    return (message.role in ("user", "system")
            and metadata.get("_openjiuwen_prompt_attachment_history") is True)


def select(ctx, marker):
    mc = ctx.inputs.model_context
    original = mc.get_messages()
    active = False
    selected = []
    # Current turn marker precedes external text. Ambiguity is fail-closed.
    for msg in original:
        # 0.2.11 persists prompt attachments as UserMessage. They are host
        # metadata within the current turn and never select another task.
        if msg.role == "user" and not _attachment(msg):
            found = MARK.findall(str(msg.content))
            if len(found) > 1:
                raise PermissionError("ambiguous task")
            active = found == [marker]
        if active or msg.role == "system":
            selected.append(msg)
    if not active:
        raise PermissionError("unbound context")
    if len(original) != len(selected):
        if "_opa_window" in ctx.extra:
            raise PermissionError("concurrent projection")
        mc.set_messages(selected)
        ctx.extra["_opa_window"] = mc, original, deepcopy(mc.get_messages())


def restore(ctx):
    prior = ctx.extra.pop("_opa_window", None)
    if prior:
        mc, original, selected = prior
        current = mc.get_messages()
        # The host commits new prompt attachments between the callbacks.
        # Restore prior task history without losing that new metadata.
        appended = current[len(selected):]
        if current[:len(selected)] != selected or not all(map(_attachment, appended)):
            raise PermissionError("model context changed")
        mc.set_messages([*original, *appended])
