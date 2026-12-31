"""Fixed-target client exports for the split Gateway and the 0.1.2 host."""
from importlib.util import find_spec

if find_spec("agent_gateway.southbound.orchestration.static") is not None:
    # StaticAgentClient owns business dispatch. The owner wrapper delegates to
    # it and must not run a second SouthboundAgentClient dispatch pipeline.
    from agent_gateway.southbound.client import AgentServerClient as OwnerClientBase
    from agent_gateway.southbound.orchestration.static.client import StaticAgentClient, build_static_client
    from agent_gateway.southbound.orchestration.static.router import StaticRouter
else:
    from agent_gateway.southbound.orchestration.client import (
        SouthboundAgentClient as OwnerClientBase, StaticAgentClient, build_static_client,
    )
    from agent_gateway.southbound.orchestration.static_router import StaticRouter

__all__ = ["OwnerClientBase", "StaticAgentClient", "StaticRouter", "build_static_client"]
