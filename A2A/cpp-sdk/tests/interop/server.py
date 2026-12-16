import uvicorn
from starlette.applications import Starlette
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import Task, TaskStatus, TaskState, Part
from a2a.types import AgentCard, AgentInterface, AgentCapabilities, AgentSkill


class WaitingExecutor(AgentExecutor):
    async def execute(self, context, event_queue):
        await event_queue.enqueue_event(Task(
            id=context.task_id, context_id=context.context_id, history=[context.message],
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
        ))
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.start_work()
        await updater.add_artifact([Part(text="hello")], last_chunk=True)
        await updater.requires_input()

    async def cancel(self, context, event_queue):
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def build_app(host, port):
    route = "/jsonrpc"
    interface = AgentInterface(
        url=f"http://{host}:{port}{route}", protocol_version="1.0", protocol_binding="JSONRPC"
    )
    waiting = AgentSkill(id="wait", name="Wait", description="Wait for input", tags=["test"])
    card = AgentCard(
        name="Interop", version="1.0.0", description=waiting.description,
        skills=[waiting], supported_interfaces=[interface],
        default_input_modes=["text/plain"], default_output_modes=["text/plain"],
        capabilities=AgentCapabilities(streaming=True),
    )
    handler = DefaultRequestHandler(WaitingExecutor(), InMemoryTaskStore(), card)
    routes = create_agent_card_routes(card) + create_jsonrpc_routes(handler, route)
    return Starlette(routes=routes)


if __name__ == "__main__":
    host, port = "127.0.0.1", 18765
    uvicorn.run(build_app(host, port), host=host, port=port)
