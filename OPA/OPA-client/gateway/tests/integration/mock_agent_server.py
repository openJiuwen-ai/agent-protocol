"""Mock AgentServer for the Gateway OPA WebSocket example."""
import asyncio
import json
import sys
from uuid import uuid4

from e2a.agent_models import AgentResponseChunk
from e2a.wire_codec import encode_agent_chunk_for_wire
from websockets.legacy.server import serve


class MockAgentServer:
    def __init__(self):
        self.pending = {}
        self.bob_sessions = set()

    async def handler(self, ws):
        await ws.send(json.dumps({"type": "event", "event": "connection.ack",
                                  "payload": {"status": "ready", "readiness": "AGENT_READY"}}))
        async for raw in ws:
            request = json.loads(raw)
            rid, params = request["request_id"], request["params"]
            session = request.get("session_id")
            print("OPA_DEBUG agent request", request["channel"], request["method"], flush=True)
            if request["method"] == "session.get_metadata":
                frames = [{"session_id": session or params["session_id"], "mode": "agent"}]
            elif request["method"] == "session.create" and request["channel"] == "ag-ui":
                assert request["user_id"] == "bob"
                session = "opa-" + params["create_token"]
                assert session not in self.bob_sessions
                self.bob_sessions.add(session)
                frames = [{"session_id": session}]
            elif request["method"] == "chat.send" and request["channel"] == "ag-ui":
                assert session in self.bob_sessions and request["user_id"] == "bob"
                assert "\nHello Bob\n</opa-external>" in params["query"]
                await self.send(ws, rid, "ag-ui", {"event_type": "execution.status", "request_id": rid,
                                                   "state": "accepted"}, complete=False)
                print("OPA_BOB_RECEIVED alice", flush=True)
                frames = [{"event_type": "chat.final", "content": "Hello Alice"}]
            elif request["method"] == "session.delete" and request["channel"] == "ag-ui":
                assert session == params["session_id"]
                self.bob_sessions.remove(session)
                print(f"OPA_SECRETARY_CLOSED {session}", flush=True)
                frames = [{"closed": True}]
            elif request["method"] != "chat.send" or request["channel"] != "tui":
                continue
            elif params.get("source") == "client_tool_interrupt":
                answer, = params["answers"]
                expected_session, tool = self.pending.pop(answer["interrupt_id"])
                assert session == expected_session and answer["request_id"] == answer["interrupt_id"]
                assert not answer["result"]["is_error"], answer
                result = json.loads(answer["result"]["content"][0]["text"])
                if tool == "opa_find":
                    assert result["agent"]["data"]["name"] == "bob", result
                    print("OPA_FIND_OK bob", flush=True)
                    frames = [self.tool_request(session, "opa_send", {
                        "to": result["agent"], "parts": [{"type": "text", "text": "Hello Bob"}],
                    })]
                else:
                    assert result["status"] == "delivered" and result["reply"] == "Hello Alice", result
                    assert result["task"]
                    print("OPA_SEND_OK bob", flush=True)
                    frames = [{"event_type": "chat.final", "content": result["reply"]}]
            else:
                assert "opa-owner" in params["plugin_names"]
                frames = [self.tool_request(session, "opa_find", {"name": "Bob"})]
            await self.send(ws, rid, request["channel"], frames[0])

    async def send(self, ws, rid, channel, payload, *, complete=True):
        chunk = AgentResponseChunk(request_id=rid, channel_id=channel, payload=payload, is_complete=complete)
        sequence = 1 if channel == "ag-ui" and payload.get("event_type") == "chat.final" else 0
        await ws.send(json.dumps(encode_agent_chunk_for_wire(chunk, response_id=rid, sequence=sequence)))

    def tool_request(self, session, tool, arguments):
        call_id = uuid4().hex
        self.pending[call_id] = session, tool
        return {"event_type": "chat.client_tool_request", "source": "client_tool_interrupt",
                "interrupt_id": call_id, "request_id": call_id, "tool_name": tool, "arguments": arguments}


async def main(port):
    async with serve(MockAgentServer().handler, "127.0.0.1", port, ping_timeout=60) as server:
        print(f"MOCK_READY ws://127.0.0.1:{port}", flush=True)
        await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))
