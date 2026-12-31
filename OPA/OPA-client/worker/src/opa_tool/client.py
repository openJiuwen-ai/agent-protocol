"""AgentServer owner-session client for the OPA push and ACK contract."""

import asyncio
from uuid import uuid4

from opa_tool_common.schemas import OWNER_TOOLS


class OPAToolClient:
    def __init__(self, send_push):
        self.send_push = send_push
        self._pending = {}

    async def invoke(self, session, tool, args, *, call_id=None, timeout=90):
        if not isinstance(session, str) or not session or tool not in OWNER_TOOLS or not isinstance(args, dict):
            raise ValueError("Invalid OPA owner tool invocation")
        call_id = call_id or "call_" + uuid4().hex
        key = session, call_id
        if not isinstance(call_id, str) or len(call_id) > 128 or key in self._pending:
            raise ValueError("Invalid or pending OPA call ID")
        future = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            async with asyncio.timeout(timeout):
                sent = await self.send_push({
                    "session_id": session,
                    "payload": {"jsonrpc": "2.0", "event_type": "opa.call", "id": call_id, "method": "opa.call",
                                "params": {"session": session, "tool": tool, "args": args}},
                })
                if sent is False:
                    return self._unreachable(call_id)
                return await future
        except (TimeoutError, OSError):
            return self._unreachable(call_id)
        finally:
            self._pending.pop(key, None)

    def on_call_ack(self, params):
        session, call_id = params.get("session"), params.get("call_id", params.get("jsonrpc_id"))
        if (not isinstance(session, str) or not isinstance(call_id, str)
                or params.get("jsonrpc_id", call_id) != call_id or type(params.get("ok")) is not bool):
            return {"ack": False, "reason": "invalid_ack"}
        key = session, call_id
        future = self._pending.get(key)
        if future is None or future.done():
            return {"ack": False, "reason": "unknown_call"}
        value = params.get("result" if params["ok"] else "error")
        if not isinstance(value, dict):
            return {"ack": False, "reason": "invalid_ack"}
        future.set_result({"is_error": not params["ok"], "content": value})
        return {"ack": True}

    def on_disconnect(self):
        for (_, call_id), future in self._pending.items():
            if not future.done():
                future.set_result(self._unreachable(call_id))

    @staticmethod
    def _unreachable(call_id):
        return {"is_error": True, "content": {"error": "unreachable", "call_id": call_id,
                "message": "OPA ACK unavailable. Retain the original call ID to check the outcome."}}
