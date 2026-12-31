"""Jiuwenswarm runtime-plugin declarations for a main Work agent."""

from openjiuwen.core.foundation.tool import ClientTool, ToolCard
from openjiuwen.core.single_agent.rail.base import AgentRail
from opa_tool_common.schemas import TOOLS


class OwnerRail(AgentRail):
    """Lifecycle anchor for the main-agent plugin's declarative tools."""


    @classmethod
    def from_plugin_context(cls, *, params, context):
        rail = cls()
        runtime = context.extras.get("plugin_runtime")
        return runtime.register_resource(rail) if runtime is not None else rail


class OwnerTool(ClientTool):
    def __init__(self):
        description, schema = TOOLS[self.tool_name]
        super().__init__(ToolCard(name=self.tool_name, description=description, input_params=schema))

    def build_request(self, arguments, context):
        return {"input": arguments}


class Find(OwnerTool):
    tool_name = "opa_find"


class Send(OwnerTool):
    tool_name = "opa_send"


class Task(OwnerTool):
    tool_name = "opa_task"


class Close(OwnerTool):
    tool_name = "opa_close"
