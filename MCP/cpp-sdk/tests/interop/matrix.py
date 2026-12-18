import asyncio
import json
import sys
from importlib.metadata import version
from pathlib import Path

import mcp

modern = version('mcp') == '2.3.0'
stdio = sys.argv[2] == 'stdio'
url = 'http://127.0.0.1:18764/mcp'


def serve():
    if modern:
        from mcp.server import MCPServer
        server = MCPServer('interop')
    else:
        from mcp.server.fastmcp import FastMCP
        server = FastMCP('interop', host='127.0.0.1', port=18764)

    @server.tool()
    def echo(user_query: str) -> str:
        with Path('calls').open('a') as output:
            print(user_query, file=output)
        return user_query

    options = {'host': '127.0.0.1', 'port': 18764} if modern and not stdio else {}
    server.run(transport='stdio' if stdio else 'streamable-http', **options)


async def check(client):
    assert any(tool.name == 'echo' for tool in (await client.list_tools()).tools)
    response = await client.call_tool('echo', {'user_query': 'matrix'})
    assert json.loads(response.content[0].text) == {'user_query': 'matrix'}


async def run():
    params = mcp.StdioServerParameters(command='./peer', args=['serve', 'stdio'])
    if modern:
        async with mcp.Client(params if stdio else url) as client:
            assert client.protocol_version == '2026-07-28'
            await check(client)
        return
    from mcp.client.streamable_http import streamablehttp_client
    async with (mcp.stdio_client(params) if stdio else streamablehttp_client(url)) as streams:
        async with mcp.ClientSession(*streams[:2]) as client:
            assert (await client.initialize()).protocolVersion == '2025-06-18'
            await check(client)


if sys.argv[1] == 'serve':
    serve()
else:
    asyncio.run(run())
