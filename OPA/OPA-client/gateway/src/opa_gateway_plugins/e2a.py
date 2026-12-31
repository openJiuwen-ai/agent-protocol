"""Bridge Gateway-owned E2A client tool batches to OPAService."""
from contextlib import aclosing, nullcontext
from copy import copy
from inspect import getattr_static
import json
import os
from uuid import uuid4

TOOLS = {"run_skill_command", "opa_find", "opa_send", "opa_notify", "opa_ask", "opa_task", "opa_close"}
SOURCE = "client_tool_interrupt"


class LegacyOPAStream:
    def __init__(self, service, accounts, *, classify_error=None, native_owner=True, web_accounts=None, owner_turn=None):
        self.service = service
        if not native_owner:
            raise ValueError("Only native Jiuwenswarm ClientTool bridging is supported")
        self.accounts = accounts
        self.web_accounts = web_accounts
        self.owner_turn = owner_turn
        self.classify_error = classify_error

    async def stream(self, client, envelope):
        native_owner = bool(envelope.user_id) or envelope.channel == "tui"
        principal = envelope.user_id or "tui"
        account = principal
        if envelope.channel == "web" and self.web_accounts is not None:
            account = self.web_accounts.get(principal)
        token = self.accounts.get(account) if account else None
        if (envelope.method != "chat.send" or envelope.channel not in ({"web", "tui"} if native_owner else {"tui"})
                or not envelope.session_id or not token):
            async with aclosing(client.send_request_stream(envelope)) as chunks:
                async for chunk in chunks:
                    yield chunk
            return
        self.service.bind_session(envelope.session_id, principal, token)
        # One scope spans model output, Gateway dispatch and every ClientTool resume.
        turn = self.owner_turn(principal, envelope.session_id, envelope.channel) if self.owner_turn else nullcontext()
        with turn:
            async with aclosing(self._stream_bound(client, envelope, principal, token, native_owner=native_owner)) as chunks:
                async for chunk in chunks:
                    yield chunk

    async def stream_secretary(self, client, envelope, *, task_id, reply=None,
                               on_accept=None, on_pending=None):
        """Consume a trusted task's secretary flow, including confirmation resumes."""
        principal, session = envelope.user_id, envelope.session_id
        token = uuid4().hex
        self.service.bind_secretary(session, principal, token, task_id, reply=reply)
        try:
            envelope = self._prepare_skill(envelope, principal, token)
            async with aclosing(self._stream_bound(
                client, envelope, principal, token, secretary=True,
                on_accept=on_accept, on_pending=on_pending,
            )) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            self.service.unbind_secretary(session, principal)

    async def stream_application_secretary(self, client, envelope, *, task_id, reply=None,
                                           on_accept=None, on_pending=None):
        """Run a bound secretary turn on a AgentServer's native AG-UI channel."""
        if envelope.method != "chat.send" or not envelope.session_id:
            raise ValueError("Secretary turn must use its task session")
        request = copy(envelope)
        request.channel = "ag-ui"
        request.params = {"query": envelope.params["query"]}
        async with aclosing(self.stream_secretary(
            client, request, task_id=task_id, reply=reply, on_accept=on_accept, on_pending=on_pending,
        )) as chunks:
            async for chunk in chunks:
                yield chunk

    def _commands(self, envelope, principal, token):
        return bool(getattr_static(self.service, "allows_commands", None) and
                    self.service.allows_commands(envelope.session_id, principal, token))

    def _prepare_skill(self, envelope, principal, token):
        from opa_tool_common.schemas import tool_specs
        if envelope.channel != "ag-ui":
            raise ValueError("Secretary execution requires the native AG-UI channel")
        text = envelope.params["query"]
        if getattr_static(self.service, "bind_request", None):
            self.service.bind_request(envelope.session_id, principal, token, text)
        specs = tool_specs("secretary", commands=self._commands(envelope, principal, token))
        if getattr_static(self.service, "allowed_tools", None):
            allowed = self.service.allowed_tools(principal, "secretary")
            specs = [spec for spec in specs if spec["function"]["name"] in allowed]
        # Bind the original message first. Only trusted Skill text may precede it.
        if (any(spec["function"]["name"] == "run_skill_command" for spec in specs)
                and getattr_static(self.service, "command_guide", None)):
            guide = self.service.command_guide(envelope.session_id, principal, token)
            if guide:
                text = guide + "\n\n" + text
        local = copy(envelope)
        local.params = {"query": text, "client_tools": [spec["function"] for spec in specs]}
        if os.environ.get("OPA_JIUWENSWARM_VERSION") == "0.2.9":
            from opa_tool_common.schemas import legacy_secretary_plugin
            local.params["plugin_names"] = [legacy_secretary_plugin(t["name"]) for t in local.params.pop("client_tools")]
        return local

    async def _stream_bound(self, client, envelope, principal, token, *, secretary=False, native_owner=False,
                            on_accept=None, on_pending=None):
        current = copy(envelope)
        current.params = dict(envelope.params or {})
        application = secretary and envelope.channel == "ag-ui"
        plugin_mode = application and "plugin_names" in current.params
        if native_owner:
            plugins = [p for p in current.params.get("plugin_names", []) if p not in ("opa-owner", "opa-skill")]
            plugins = list(dict.fromkeys([*plugins, "opa-owner"]))
            if self._commands(envelope, principal, token):
                plugins.append("opa-skill")
            current.params["plugin_names"] = plugins
            # Isolate the inner transport request without inspecting any user answers.
            if current.params.get("source") == "ask_user_interrupt":
                current.request_id = uuid4().hex
        if secretary and not application:
            raise ValueError("Secretary execution requires the native AG-UI channel")
        awaiting_acceptance = secretary and on_accept is not None
        seen = set()
        for _ in range(64):
            requests = {}
            pending = None
            foreign = False
            async with aclosing(client.send_request_stream(current)) as chunks:
                async for chunk in chunks:
                    if application and getattr(chunk, "request_id", current.request_id) != current.request_id:
                        raise ValueError("Secretary response ID mismatch")
                    payload = chunk.payload or {}
                    if application and isinstance(payload, dict) and payload.get("event_type") == "execution.status":
                        if payload.get("request_id") != current.request_id:
                            raise ValueError("Secretary execution ID mismatch")
                        if payload.get("state") in {"failed", "rejected", "cancelled"}:
                            raise RuntimeError("AgentServer secretary execution did not succeed")
                    if plugin_mode and (not isinstance(payload, dict) or payload.get("event_type") in {"chat.error", "runtime.error"}):
                        raise RuntimeError("Secretary plugin request failed")
                    if awaiting_acceptance and application and not plugin_mode and not (
                        isinstance(payload, dict) and payload.get("event_type") == "execution.status"
                        and payload.get("state") == "accepted"
                    ):
                        if chunk.is_complete:
                            raise ValueError("AgentServer returned no secretary acceptance")
                        continue
                    if awaiting_acceptance:
                        if not isinstance(payload, dict) or (
                            payload.get("event_type") in {"chat.error", "runtime.error"}):
                            raise ValueError("AgentServer did not accept the requested secretary session")
                        awaiting_acceptance = False
                        if on_accept is not None:
                            on_accept()
                    if not isinstance(payload, dict):
                        yield chunk
                        continue
                    event = payload.get("event_type")
                    if event == "chat.client_tool_request":
                        if payload.get("tool_name") not in TOOLS:
                            foreign = True
                            yield chunk
                            continue
                        if payload.get("source") != SOURCE:
                            raise ValueError("Invalid OPA tool source")
                        key = self._key(payload)
                        if key in seen:
                            raise ValueError("Duplicate OPA interrupt")
                        seen.add(key)
                        requests[key] = payload
                        continue
                    if payload.get("state") == "waiting_client_tools" and event == "execution.status":
                        if payload.get("request_id") != current.request_id:
                            raise ValueError("OPA execution ID mismatch")
                        pending = payload.get("pending_client_tools")
                        if requests:
                            continue
                    if chunk.is_complete and requests:
                        continue
                    yield chunk
            if not requests:
                if awaiting_acceptance:
                    raise ValueError("AgentServer returned no secretary acceptance")
                return
            # Native Web/TUI ends its turn after emitting individual tool requests.
            # AG-UI also publishes an authoritative batch summary.
            if (native_owner or plugin_mode) and pending is None:
                pending = list(requests.values())
            if (foreign or not isinstance(pending, list) or len(pending) != len(requests)
                    or {self._key(item) for item in pending} != requests.keys()):
                raise ValueError("OPA requests do not match the pending E2A batch")
            answers = []
            for (interrupt_id, request_id), payload in requests.items():
                try:
                    arguments = payload.get("arguments")
                    if isinstance(arguments, str):
                        arguments = json.loads(arguments)
                    # Native ClientTool pauses have a 30 s unattended grace period.
                    # Leave room for transport and resume. Longer work stays on the same task.
                    if native_owner and payload["tool_name"] == "opa_send" and isinstance(arguments, dict):
                        # All calls in a batch share one pause. Waiting for multiple
                        # remote model turns sequentially can expire the entire batch.
                        limit = 0 if len(requests) > 1 else 15000
                        wait = arguments.get("wait_ms", 15000)
                        if type(wait) is int and limit < wait <= 30000:
                            arguments = {**arguments, "wait_ms": limit}
                    value = await self.service.dispatch(
                        session=envelope.session_id, user=principal,
                        token=token, tool=payload["tool_name"],
                        arguments=arguments, on_pending=on_pending,
                    )
                    error = False
                except Exception as exc:
                    detail = self.classify_error(exc) if self.classify_error is not None else None
                    if detail is None and not isinstance(exc, (ValueError, PermissionError, KeyError, RuntimeError)):
                        raise
                    value, error = {"error": (detail or {}).get("message", "OPA tool call rejected")}, True
                answers.append({"interrupt_id": interrupt_id, "request_id": request_id,
                                "result": {"is_error": error, "content": [
                                    {"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}})
            current = copy(envelope)
            current.request_id = uuid4().hex
            current.method = "chat.send"
            current.params = {"source": SOURCE, "answers": answers}
            if native_owner:
                current.params["plugin_names"] = plugins
            if application:
                key = "plugin_names" if plugin_mode else "client_tools"
                current.params[key] = envelope.params[key]
        raise RuntimeError("OPA tool round limit exceeded")

    @staticmethod
    def _key(payload):
        key = payload.get("interrupt_id"), payload.get("request_id")
        if not all(isinstance(value, str) and value.strip() for value in key):
            raise ValueError("Invalid E2A interrupt identifiers")
        return key


# Historical public import used by existing hosts.
OPAStream = LegacyOPAStream
