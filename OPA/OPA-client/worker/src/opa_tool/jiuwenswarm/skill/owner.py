"""Native owner Skill command capability. No workflow entry point."""
from opa_tool.jiuwenswarm.owner.owner import OwnerRail, OwnerTool


class SkillCommandRail(OwnerRail):
    pass


class SkillCommand(OwnerTool):
    tool_name = "run_skill_command"
