import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from google.protobuf.json_format import Parse
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.types import AgentCard, CancelTaskRequest, GetTaskRequest, ListTasksRequest, TaskState
from client import request


@asynccontextmanager
async def server(database):
    process = subprocess.Popen([sys.argv[1], database])
    try:
        async with httpx.AsyncClient() as http:
            for _ in range(100):
                assert process.poll() is None
                try:
                    card = await http.get('http://127.0.0.1:18765/.well-known/agent-card.json')
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                raise TimeoutError('server startup')
            agent = Parse(card.text, AgentCard())
            yield JsonRpcTransport(http, agent, agent.supported_interfaces[0].url, is_shared_httpx=True)
    finally:
        process.terminate()
        process.wait(timeout=10)


async def main(database):
    async with server(database) as client:
        task = (await client.send_message(request())).task
        query = GetTaskRequest(id=task.id)
        snapshot = await client.get_task(query)
        assert snapshot.history and snapshot.artifacts
    async with server(database) as client:
        assert await client.get_task(query) == snapshot
        page = await client.list_tasks(ListTasksRequest(include_artifacts=True))
        assert list(page.tasks) == [snapshot]
        await client.cancel_task(CancelTaskRequest(id=task.id))
    async with server(database) as client:
        assert (await client.get_task(query)).status.state == TaskState.TASK_STATE_CANCELED
        print('PASS: snapshot, history, artifacts, list and cancellation across two restarts')


if __name__ == '__main__':
    with TemporaryDirectory() as directory:
        asyncio.run(main(Path(directory) / 'tasks.db'))
