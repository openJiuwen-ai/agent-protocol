"""OPAClient adapter for Gateway transports that preserve southbound Source."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from html import escape
import json

from opa_service import Context, OutcomeUnknown
from opa_service.core.protocol import TOOLS, validate
from opa_service.core.runtime import ToolDenied


def _external(value):
    return "<opa-external>" + escape(value, quote=False) + "</opa-external>"


def _for_model(result):
    value = deepcopy(result)
    if isinstance(value, dict):
        if "question" in value:
            value["question"] = _external(value["question"])
        parts = list(value.get("reply", {}).get("parts", []))
        for entry in value.get("messages", []):
            parts.extend(entry["message"]["parts"])
        for part in parts:
            if part["type"] == "text":
                part["text"] = _external(part["text"])
    return value


class OPAHook:
    """One instance per Gateway. Only the authenticated host may register turns."""

    def __init__(self, service, resume):
        self.service = service
        self.resume = resume
        self.sessions = {}
        self.reserved = set()

    async def login(self, connection, *, username, password):
        """Authenticate before an Agent or chat session exists. The host supplies the connection."""
        request = dict(type="login", credentials=dict(username=username, password=password))
        return await self.service.dispatch(request, Context("login", connection=connection))

    def bind(self, source, context, *, native_session=None):
        if (not isinstance(context, Context) or source.target is None or not source.session_id
                or source.session_id != (native_session or context.session) or context.source != "e2a"
                or (native_session and context.role != "secretary")
                or not context.agent or not context.connection or context.role not in ("owner", "secretary")):
            raise PermissionError("untrusted session")
        if context.role == "secretary" and not (context.task and context.request_id and context.claim):
            raise PermissionError("secretary claim required")
        self.sessions[context.agent, source.session_id] = (source.target, context)

    def unbind(self, context, *, native_session=None):
        key = context.agent, native_session or context.session
        current = self.sessions.get(key)
        if current and current[1] == context:
            self.sessions.pop(key)
            self.reserved = {k for k in self.reserved if k[:2] != key}

    async def _answer(self, context, event):
        call = json.dumps([event["request_id"], event["interrupt_id"]], separators=(",", ":"))
        request = dict(type="tool", tool=event["tool_name"], arguments=event["arguments"])
        try:
            result = await self.service.dispatch(request, replace(context, call=call))
            value, error = _for_model(result), False
        except ToolDenied as exc:
            value, error = dict(reason=str(exc), retryable=False), True
        except OutcomeUnknown as exc:
            value, error = dict(reason="outcome_unknown", task=exc.task, message_id=exc.message_id), True
        except Exception:
            value, error = dict(reason="tool_rejected"), True
        content = [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]
        return dict(request_id=event["request_id"], interrupt_id=event["interrupt_id"],
                    result=dict(content=content, is_error=error))

    async def resume_answer(self, context, event, call):
        validate("ClientToolEvent", event)
        if call != json.dumps([event["request_id"], event["interrupt_id"]], separators=(",", ":")):
            raise PermissionError("unexpected recovery interrupt")
        return await self._answer(context, event)

    async def complete(self, agent, source, events):
        """Run one complete OPA batch and hand chat.send to the original connection once."""
        key = agent, source.session_id
        binding = self.sessions.get(key)
        if not binding or source.target is None or binding[0] != source.target:
            raise PermissionError("unexpected southbound source")
        events = deepcopy(events)
        if not events:
            raise ValueError("empty batch")
        ids = set()
        for event in events:
            validate("ClientToolEvent", event)
            if event["tool_name"] not in {*TOOLS, "opa_find"}:
                raise ValueError("mixed batch requires host coordination")
            identity = (*key, event["request_id"], event["interrupt_id"])
            if identity in ids or identity in self.reserved:
                raise ValueError("duplicate tool interrupt")
            ids.add(identity)
        self.reserved.update(ids)
        answers = await asyncio.gather(*(self._answer(binding[1], event) for event in events))
        if self.sessions.get(key) is not binding:
            raise PermissionError("session replaced")
        params = dict(source="client_tool_interrupt", answers=answers)
        validate("ClientToolResumeParams", params)
        await self.resume(source, binding[1], params)
        return True
