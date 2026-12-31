"""Agent Server extension for OPA_BINDING_MODE=e2a."""
from e2a.hooks import AgentServerHookEvents
from opa_tool.collaboration.bindings import Bindings


async def register_extensions(registry):
    bindings = Bindings()
    if bindings.remote:
        async def receive(ctx):
            bindings.receive(ctx.session_id, ctx.request_id, ctx.params)

        registry.register(AgentServerHookEvents.BEFORE_CHAT_REQUEST, receive)
    return []
