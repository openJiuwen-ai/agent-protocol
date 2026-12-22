import asyncio
from uuid import uuid4

import httpx
from google.protobuf.json_format import Parse
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.utils.errors import InvalidParamsError, TaskNotFoundError
from a2a.types import (
    AgentCard, CancelTaskRequest, GetTaskRequest, ListTasksRequest, Message,
    Part, Role, SendMessageRequest, TaskState, SubscribeToTaskRequest,
)


def request():
    return SendMessageRequest(message=Message(
        role=Role.ROLE_USER, message_id=str(uuid4()), parts=[Part(text="hello")]
    ))


async def main():
    async with httpx.AsyncClient() as http:
        response = await http.get("http://127.0.0.1:18765/.well-known/agent-card.json")
        card = Parse(response.text, AgentCard())
        endpoint = next(i for i in card.supported_interfaces
                        if i.protocol_binding == "JSONRPC" and i.protocol_version == "1.0")
        client = JsonRpcTransport(http, card, endpoint.url, is_shared_httpx=True)
        task = (await client.send_message(request())).task
        assert task.id
        query = GetTaskRequest(id=task.id)
        assert (await client.get_task(query)).id == task.id
        page = await client.list_tasks(ListTasksRequest(page_size=1, context_id=task.context_id))
        assert page.tasks[0].id == task.id
        assert not page.tasks[0].artifacts
        snapshots = [event async for event in client.subscribe(SubscribeToTaskRequest(id=task.id))]
        assert snapshots[0].task.id == task.id
        await client.cancel_task(CancelTaskRequest(id=task.id))
        assert (await client.get_task(query)).status.state == TaskState.TASK_STATE_CANCELED
        events = [event async for event in client.send_message_streaming(request())]
        assert any(event.status_update.status.state == TaskState.TASK_STATE_INPUT_REQUIRED for event in events)
        first = await client.list_tasks(ListTasksRequest(page_size=1, include_artifacts=True))
        assert first.total_size == 2 and first.next_page_token
        assert first.tasks[0].artifacts[0].parts[0].text == "hello"
        last = await client.list_tasks(ListTasksRequest(
            page_size=1, include_artifacts=True, page_token=first.next_page_token))
        assert last.tasks[0].id == task.id and not last.next_page_token
        try:
            await client.get_task(GetTaskRequest(id=str(uuid4())))
        except TaskNotFoundError:
            pass
        else:
            raise AssertionError("Expected TaskNotFoundError")
        try:
            await client.list_tasks(ListTasksRequest(page_size=101))
        except InvalidParamsError:
            pass
        else:
            raise AssertionError("Expected InvalidParamsError")


if __name__ == '__main__':
    asyncio.run(main())
