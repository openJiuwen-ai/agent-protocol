"""Expose OPA owner tools through MCP using a host-bound invocation."""

from collections.abc import Awaitable, Callable
import json
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server

from opa_tool_common.schemas import tool_specs


OwnerInvocation = Callable[
    [str, dict[str, Any]], Awaitable[dict[str, Any]]
]


def create_owner_server(invoke: OwnerInvocation) -> Server:
    """Create an MCP server whose invocation is already bound by the host.

    The host supplies the authenticated owner session. The model only selects
    a tool and supplies its business arguments.
    """
    server = Server("opa-owner")
    tool_definitions = [
        types.Tool(
            name=spec["function"]["name"],
            description=spec["function"]["description"],
            inputSchema=spec["function"]["parameters"],
        )
        for spec in tool_specs("owner")
    ]
    tool_names = {tool.name for tool in tool_definitions}

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return tool_definitions

    @server.call_tool()
    async def call_tool(
        name: str, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        if name not in tool_names:
            return types.CallToolResult(
                isError=True,
                content=[types.TextContent(type="text", text="Unknown OPA owner tool")],
            )
        result = await invoke(name, arguments)
        content = result["content"]
        return types.CallToolResult(
            isError=result["is_error"],
            content=[types.TextContent(type="text", text=json.dumps(content, ensure_ascii=False))],
            structuredContent=content,
        )

    return server
