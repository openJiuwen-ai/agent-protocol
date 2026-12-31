"""Copied into each native plugin at install time. Each instance has one fixed role."""
from openjiuwen.core.single_agent.rail.base import AgentRail


def _restrict(manager, allowed):
    from jiuwenswarm.runtime.tool_allowlist import install_tool_allowlist
    install_tool_allowlist(manager, sorted(allowed))


class OPARail(AgentRail):
    role = None
    allowed = frozenset()

    @classmethod
    def from_plugin_context(cls, *, params, context):
        rail = cls()
        runtime = context.extras.get("plugin_runtime")
        return runtime.register_resource(rail) if runtime is not None else rail

    def init(self, agent):
        manager = agent.ability_manager
        prior = getattr(manager, "_opa_role", None)
        if prior and prior != self.role:
            raise PermissionError("mixed OPA roles")
        if not prior and self.role == "secretary":
            _restrict(manager, self.allowed)
        manager._opa_role = self.role

    async def before_tool_call(self, ctx):
        name = ctx.inputs.tool_name
        if name not in self.allowed and (self.role == "secretary" or name.startswith("opa_")):
            raise PermissionError("tool not available for this OPA role")
