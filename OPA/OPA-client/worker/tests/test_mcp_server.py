import asyncio
from functools import partial

from mcp.shared.memory import create_connected_server_and_client_session

from opa_tool.client import OPAToolClient
from opa_tool.mcp_server import create_owner_server


def test_mcp_owner_calls_use_the_bound_session():
    async def exercise():
        pushes = []

        async def send_push(wire):
            pushes.append(wire)
            request = wire["payload"]
            ack = client.on_call_ack({
                "session": wire["session_id"],
                "call_id": request["id"],
                "ok": request["params"]["tool"] == "opa_find",
                "result": {"agent": {"identifier": "urn:test:bob"}},
                "error": {"error": "not_found"},
            })
            assert ack == {"ack": True}
            return True

        client = OPAToolClient(send_push)
        server = create_owner_server(partial(client.invoke, "alice-owner"))
        async with create_connected_server_and_client_session(server) as mcp:
            tools = await mcp.list_tools()
            assert {tool.name for tool in tools.tools} == {
                "opa_find", "opa_send", "opa_task", "opa_close",
            }

            result = await mcp.call_tool("opa_find", {"name": "Bob"})
            assert not result.isError
            assert result.structuredContent == {"agent": {"identifier": "urn:test:bob"}}
            assert pushes[0]["session_id"] == "alice-owner"
            assert pushes[0]["payload"]["params"]["args"] == {"name": "Bob"}

            failed = await mcp.call_tool("opa_task", {"task": "missing"})
            assert failed.isError
            assert failed.structuredContent == {"error": "not_found"}

            spoofed = await mcp.call_tool("opa_find", {"name": "Bob", "session": "bob-owner"})
            unauthorized = await mcp.call_tool("opa_ask", {"question": "Why?"})
            assert spoofed.isError and unauthorized.isError
            assert len(pushes) == 2

    asyncio.run(exercise())
