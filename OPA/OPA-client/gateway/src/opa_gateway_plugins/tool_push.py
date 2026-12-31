"""Owner OPA tool RPCs on the AgentServer's existing E2A connection."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from copy import copy
from hashlib import sha256
import json
import logging
from uuid import uuid4

from e2a.gateway_normalize import e2a_from_agent_fields

from opa_tool_common.schemas import OWNER_TOOLS

logger = logging.getLogger(__name__)


class OPAToolPush:
    def __init__(self, service, accounts, *, journal, classify_error=None):
        self.service = service
        self.accounts = accounts
        self.journal = journal
        self.classify_error = classify_error
        self.turns = {}
        self.tasks = set()

    @asynccontextmanager
    async def track_turn(self, envelope):
        principal = envelope.user_id or "tui"
        session = envelope.session_id
        token = self.accounts.get(principal)
        if (envelope.method != "chat.send" or envelope.channel not in {"tui", "web"}
                or (envelope.channel == "web" and not envelope.user_id) or not session or not token):
            yield envelope
            return
        turns = self.turns.setdefault(session, {})
        turns[envelope.request_id] = (principal, envelope.channel)
        self.service.bind_session(session, principal, token)
        try:
            request = copy(envelope)
            request.params = {**(envelope.params or {}), "opa_tool_transport": "push"}
            yield request
        finally:
            turns.pop(envelope.request_id, None)
            if not turns:
                self.turns.pop(session, None)

    async def stream(self, client, envelope):
        async with self.track_turn(envelope) as request:
            async with aclosing(client.send_request_stream(request)) as chunks:
                async for chunk in chunks:
                    yield chunk

    def submit(self, client, wire, payload, *, origin=None):
        task = asyncio.create_task(self._handle(client, wire, payload, origin=origin))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _handle(self, client, wire, payload, *, origin=None):
        session = wire.get("session_id")
        call_id = payload.get("id")
        params = payload.get("params")
        if (not isinstance(session, str) or not isinstance(call_id, str) or not 0 < len(call_id) <= 128
                or payload.get("jsonrpc", "2.0") != "2.0" or payload.get("method") != "opa.call"
                or not isinstance(params, dict)
                or params.get("session") != session):
            return
        turns = self.turns.get(session, {})
        if origin is not None:
            active = turns.get(origin.request_id)
            if active is None or active[0] != origin.principal:
                return
        elif len(turns) == 1:
            active = next(iter(turns.values()))
        else:
            return
        principal, channel = active
        tool, arguments = params.get("tool"), params.get("args")
        outcome = {"ok": False, "error": {"error": "invalid_call", "message": "OPA tool call rejected"}}
        if isinstance(tool, str) and tool in OWNER_TOOLS and isinstance(arguments, dict):
            key = principal, session, call_id
            fingerprint = sha256(json.dumps([tool, arguments], sort_keys=True).encode()).hexdigest()
            store = self.journal
            try:
                fresh, outcome = await asyncio.to_thread(store.begin_tool_call, key, fingerprint)
                if fresh:
                    outcome = await self._execute(principal, session, tool, arguments)
                    await asyncio.to_thread(store.finish_tool_call, key, outcome)
            except Exception:
                logger.exception("OPA tool call storage failed")
                outcome = {"ok": False, "error": {"error": "outcome_unknown",
                                                  "message": "OPA call outcome could not be recorded"}}
        envelope = e2a_from_agent_fields(
            request_id=uuid4().hex, session_id=session, user_id=principal, channel_id=channel,
            req_method="opa.call.ack", params={"session": session, "call_id": call_id,
                                              "jsonrpc_id": call_id, **outcome},
            metadata={"no_cold_start": True},
        )
        try:
            reply = origin.reply if origin is not None else client.send_request
            response = await reply(envelope, timeout=10)
            if not response.ok:
                logger.warning("AgentServer rejected OPA tool ACK")
        except Exception:
            logger.warning("Could not acknowledge OPA tool call", exc_info=True)

    async def _execute(self, principal, session, tool, arguments):
        try:
            result = await self.service.dispatch(session=session, user=principal,
                                                 token=self.accounts[principal], tool=tool, arguments=arguments)
        except (ValueError, PermissionError, KeyError, RuntimeError) as exc:
            error = self.classify_error(exc) if self.classify_error is not None else None
            return {"ok": False, "error": error or {
                "error": "tool_rejected", "message": "OPA tool call rejected",
            }}
        return {"ok": True, "result": result}
