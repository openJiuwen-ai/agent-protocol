"""One plugin, scoped to each runtime Session. Gateway independently checks each call."""
import asyncio
from copy import deepcopy
from functools import partial
import json
from importlib.resources import files
import time

from jiuwenswarm.agents.harness.common.rails.permissions.root_context import (
    current_root_decision_context, root_decision_context_from_extra,
)
from jiuwenswarm.runtime.tool_allowlist import install_tool_allowlist
from openjiuwen.core.foundation.llm import ToolMessage
from openjiuwen.core.foundation.tool import ClientTool, ToolCard
from openjiuwen.core.foundation.tool.client import ClientToolUnavailable
from openjiuwen.core.single_agent.interrupt.response import InterruptKind
from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent, AgentRail
from openjiuwen.harness.prompts import PromptSection
from openjiuwen.harness.rails.interrupt.ask_user_rail import AskUserPayload, AskUserRequest
from openjiuwen.harness.rails.interrupt.interrupt_base import BaseInterruptRail

from opa_tool_common.collaboration.extended import ALL, schema
from opa_tool.collaboration.extended import review
from opa_tool_common.collaboration.resource_call import APPROVE, OPTIONS, offer, operation
from . import task_window
from opa_tool.collaboration.bindings import Bindings, digest
from opa_tool_common.collaboration import WORKER_PAUSE


def grant(ctx):
    run = getattr(ctx.inputs, "run_context", None) or ctx.extra.get("run_context")
    extra = run.get("extra") if isinstance(run, dict) else getattr(run, "extra", None)
    rc = root_decision_context_from_extra(extra) or current_root_decision_context()
    if not rc or not rc.request_id:
        raise PermissionError("unbound OPA request")
    return Bindings().read(rc.session_id, rc.request_id)


def name_of(tool):
    if isinstance(tool, dict):
        return tool.get("function", tool).get("name")
    return getattr(tool, "name", None)


class ResourceRail(BaseInterruptRail):
    """Pause the exact local write in the owner's Work chat, before ClientTool dispatch."""
    interrupt_kind = InterruptKind.ASK_USER

    def __init__(self):
        super().__init__(tool_names=["workspace_tool"])
        self.interrupt_owner = "opa.workspace.write"

    async def resolve_interrupt(self, ctx, tool_call, user_input, auto_confirm_config=None):
        binding = grant(ctx)
        args = ctx.inputs.tool_args
        if not isinstance(args, dict):
            args = json.loads(args or tool_call.arguments)
        if binding["role"] != "owner" or not tool_call.id:
            raise PermissionError()
        text = offer(binding["catalog"], args, binding.get("continuations", {}))
        answer = self.find_own_answer(ctx.extra, tool_call.id)
        if answer is None:
            question = dict(header="确认本次操作", question=text, multi_select=False, options=OPTIONS)
            return self.interrupt(AskUserRequest(payload_schema=AskUserPayload.to_schema(), questions=[question]))
        if (answer.unaddressed or answer.kind != self.interrupt_kind
                or user_input != {"answers": {text: APPROVE}}):
            return self.reject(tool_result='{"approved":false}')
        return self.approve()


class OPARail(AgentRail):
    priority = 101
    _owner_mount = None

    def callback_priority(self, event):
        return 1 if event == AgentCallbackEvent.BEFORE_MODEL_CALL else self.priority

    @classmethod
    def from_plugin_context(cls, *, params, context):
        runtime = context.extras["plugin_runtime"]
        obj = cls()
        obj.initial = Bindings().read(runtime.session_id)
        obj.role = obj.initial["role"]
        if "tools" not in obj.initial:
            raise PermissionError("OPA plugin mismatch")
        return runtime.register_resource(obj)

    def skill_root(self):
        root = files("opa_tool").joinpath("skills")
        return root.joinpath("extended")

    def init(self, agent):
        if self.role not in ("owner", "secretary"):
            raise PermissionError("invalid OPA role")
        self.agent = agent
        if self.role == "owner":
            # Mount one native Skill, never the directory shared with the secretary.
            # SkillUseRail publishes the description and serves the body on demand.
            self._mount_owner()
            return
        from .native_reviewer import SessionReviewer
        self.reviewer = SessionReviewer(agent)
        install_tool_allowlist(agent.ability_manager, sorted(ALL))
        self.scope_skills()
        doc = self.skill_root().joinpath("opa-secretary", "SKILL.md")
        text = doc.read_text(encoding="utf-8").split("---", 2)[-1].strip()
        if not text:
            raise PermissionError("missing OPA guide")
        agent.system_prompt_builder.add_section(PromptSection(
            name="opa.collaboration", content={"cn": text + "\n" + self.initial["guide"]}, priority=65))

    def _mount_owner(self):
        rail = self.agent.find_rail_by_name("SkillUseRail")
        if self._owner_mount is not None:
            if self._owner_mount.rail is rail:
                self._owner_mount.ensure_mounted()
                return
            self._owner_mount.unmount()
            self._owner_mount = None
        if rail is not None:
            self._owner_mount = rail.mount_skill_root(self.skill_root().joinpath("opa-owner"))

    def _owner_skill_visible(self, session):
        # A restored session can retain entries removed from the live catalog.
        # Both views must resolve the name to this plugin's Skill.
        mount = self._owner_mount
        if mount is None or mount.rail is not self.agent.find_rail_by_name("SkillUseRail"):
            return False
        for entries in (mount.rail.skills_meta, mount.rail.get_skills_for_session(session)):
            owner = next((s for s in entries if s.name == "opa-owner"), None)
            if owner is None or owner.directory.resolve() != mount.root:
                return False
        return True

    async def aclose(self, *, timeout, grace_timeout):
        if self._owner_mount is not None:
            self._owner_mount.unmount()
            self._owner_mount = None

    def scope_skills(self):
        rail = self.agent.find_rail_by_name("SkillUseRail")
        if rail is None:
            raise PermissionError("missing skill isolation")
        roots = [str(self.skill_root().joinpath("opa-secretary"))]
        allowed = {"opa-secretary"}
        if rail.skills_dir != roots or rail.enabled_skills != allowed:
            rail.skills_dir = roots
            rail.enabled_skills = allowed
            rail.clear_skills()

    def valid(self, ctx):
        try:
            current = grant(ctx)
            return all(self.initial[k] == current[k] for k in ("sid", "role", "identity", "guide"))
        except (PermissionError, ValueError, TypeError, KeyError):
            return False

    def allowed(self, name, ctx):
        return name in grant(ctx)["tools"] or (self.role == "owner" and isinstance(name, str)
                and not name.startswith(("opa_", "secretary_", "workspace_")))

    async def before_invoke(self, ctx):
        if self.role == "secretary":
            self.scope_skills()
        else:
            # Host Skill refreshes can rebuild the list of discovery roots.
            self._mount_owner()
        if not self.valid(ctx):
            ctx.request_force_finish({"output": "OPA_DENIED", "result_type": "answer"})

    async def before_model_call(self, ctx):
        # The host logs ordinary rail exceptions and continues the model call.
        # Start closed and explicitly end a turn that cannot be isolated.
        candidates, ctx.inputs.tools = ctx.inputs.tools or [], []
        try:
            await self._scope_model(ctx, candidates)
        except Exception:
            ctx.inputs.tools = []
            ctx.request_force_finish({"output": "OPA_DENIED", "result_type": "answer"})

    async def _scope_model(self, ctx, candidates):
        ok = self.valid(ctx)
        if self.role == "secretary":
            await self.agent.prompt_attachment_manager.bind_context(ctx).clear_section("personal_context")
            rail = self.agent.find_rail_by_name("SkillUseRail")
            if any(s.name != "opa-secretary" for s in rail.get_skills_for_session(ctx.session)):
                ok = False
        if ok and self.role == "secretary" and grant(ctx).get("segment"):
            task_window.select(ctx, grant(ctx)["segment"])
        opa_visible = self.role == "secretary" or self._owner_skill_visible(ctx.session)
        ctx.inputs.tools = [t for t in candidates if ok
                            and (opa_visible or name_of(t) not in ALL) and self.allowed(name_of(t), ctx)]
        if not ok:
            ctx.request_force_finish({"output": "OPA_DENIED", "result_type": "answer"})

    async def after_model_call(self, ctx):
        task_window.restore(ctx)

    async def on_model_exception(self, ctx):
        task_window.restore(ctx)

    async def before_tool_call(self, ctx):
        name = ctx.inputs.tool_name
        allowed = self.valid(ctx) and self.allowed(name, ctx)
        if allowed and self.role == "owner" and name in ALL:
            allowed = self._owner_skill_visible(ctx.session)
        if allowed and name in ALL:
            try:
                args = ctx.inputs.tool_args
                if not isinstance(args, dict):
                    args = json.loads(args or ctx.inputs.tool_call.arguments)
                schema.check(name, args)
                binding, call = grant(ctx), ctx.inputs.tool_call.id
                reviewer = (partial(self.reviewer, binding, call, name, args)
                            if review.needs_command_review(name, args) and self.role == "secretary" else None)
                decision = await review.assess(name, args, binding, reviewer, tool_call_id=call)
                if grant(ctx) != binding:
                    raise PermissionError("changed grant during review")
                if decision:
                    ctx.extra["opa_review"] = decision
                    allowed = decision["action"] != "deny"
                if allowed and name == "workspace_tool":
                    spec = operation(binding["catalog"], args)
                    schema.validate(spec["params"], args["args"])
                    if self.role == "owner" and spec["effect"] == "write":
                        await ResourceRail().before_tool_call(ctx)
                if allowed and name == "workspace_read":
                    allowed = args["resource_id"] == "catalog" or args["resource_id"] in binding["catalog"]["resources"]
                if allowed and self.role == "secretary":
                    record = Bindings().record_tool(binding, call, name, args)
                    if record:
                        from openjiuwen.core.session.stream import OutputSchema
                        update = dict(tool_name=name, tool_call_id=call, opa_native=record)
                        await ctx.session.write_stream(OutputSchema(
                            type="tool_update", index=0, payload={"tool_update": update}))
            except (PermissionError, TypeError, ValueError, KeyError):
                allowed = False
        if not allowed:
            ctx.inputs.tool_result = dict(success=False, status="blocked", is_error=True, error="OPA_DENIED")
            ctx.inputs.tool_msg = ToolMessage(content="OPA_DENIED", tool_call_id=ctx.inputs.tool_call.id)
            ctx.extra["_skip_tool"] = True


class OPATool(ClientTool):

    def __init__(self):
        params = deepcopy(schema.PARAMS[self.opa_name])
        super().__init__(ToolCard(name=self.opa_name, description=self.description_text, input_params=params))

    def build_request(self, arguments, context):
        try:
            binding = grant(context.callback_context)
            if self.opa_name not in binding.get("tools", ()):
                raise PermissionError()
            schema.check(self.opa_name, arguments)
            packet = {"input": arguments}
            if (review.outbound(self.opa_name, arguments, binding)
                    or review.needs_command_review(self.opa_name, arguments)):
                proof = dict(context.callback_context.extra["opa_review"])
                proof["tag"] = Bindings().review_tag(binding["sid"], proof["fingerprint"], proof["action"])
                packet["opa_review"] = proof
            return packet
        except (PermissionError, ValueError, TypeError, KeyError) as exc:
            raise ClientToolUnavailable("OPA_DENIED") from exc

    async def complete(self, arguments, result, context):
        """Consume an internal wait answer without returning a tool result to the model."""
        from openjiuwen.core.foundation.tool.client import ClientToolResult
        from openjiuwen.core.foundation.tool.schema import ToolOutput
        from openjiuwen.core.session.stream import OutputSchema
        from openjiuwen.core.single_agent.interrupt import ClientToolRequest, ToolInterruptException

        if result.failed:
            return super().complete(arguments, result, context)
        try:
            current = grant(context.callback_context)
            call = context.tool_call
            waits = current.get("waits")
            if not waits and not (isinstance(result.data, dict) and "opa_wait" in result.data):
                return super().complete(arguments, result, context)
            ticket = waits[call.id]
            if (result.data != {"opa_wait": ticket["ref"]} or
                    ticket["binding"] != digest(self.opa_name, call.id, arguments)):
                raise PermissionError()
            update = dict(tool_name=self.opa_name, tool_call_id=call.id,
                          status="in_progress", content="等待委托处理结果")
            await context.session.write_stream(OutputSchema(
                type="tool_update", index=0, payload={"tool_update": update}))
            await asyncio.sleep(min(WORKER_PAUSE, max(0, current["deadline"] - time.time())))
            if grant(context.callback_context) != current:
                raise PermissionError()
        except (PermissionError, KeyError, TypeError, ValueError):
            return ToolOutput(success=False, error="OPA_DENIED")
        request = ClientToolRequest(message="Check submitted operation", tool_name=self.opa_name,
            payload_schema=ClientToolResult.model_json_schema(), arguments=arguments,
            client_request={"opa_check": ticket["ref"]})
        raise ToolInterruptException(request=request, tool_call=call)
