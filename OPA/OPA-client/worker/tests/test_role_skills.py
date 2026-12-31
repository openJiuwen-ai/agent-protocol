"""Role-specific loading with the real JiuwenSwarm SkillUseRail, without a model."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail

from opa_tool.jiuwenswarm.collaboration import plugin


def attach(monkeypatch, skills, role="owner"):
    agent = NS(
        find_rail_by_name=lambda name: skills if name == "SkillUseRail" else None,
        system_prompt_builder=Mock(),
        ability_manager=NS(list=Mock(), list_tool_info=Mock(), execute=AsyncMock()),
    )
    rail = plugin.OPARail()
    rail.role = role
    rail.initial = dict(sid="session", role=role, identity="local", guide="本端接待范围" if role == "secretary" else "",
                        tools=["opa_reply" if role == "secretary" else "opa_find"])
    monkeypatch.setattr(plugin, "grant", lambda ctx: rail.initial)
    rail.init(agent)
    return rail


def context():
    return NS(session=None, extra={}, request_force_finish=Mock(),
              inputs=NS(tools=[dict(name="opa_find"), dict(name="read_file"), dict(name="opa_reply")],
                        tool_name="opa_find", tool_call=NS(id="call")))


def local_skill(path, name):
    folder = path / name
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: local skill\n---\nlocal instructions", encoding="utf-8")


@pytest.mark.asyncio
async def test_native_owner_mount_refresh_and_release(monkeypatch, tmp_path):
    local_skill(tmp_path, "local")
    skills = SkillUseRail(skills_dir=[str(tmp_path)])
    rail = attach(monkeypatch, skills)
    rail.agent.system_prompt_builder.add_section.assert_not_called()
    for _ in range(2):
        ctx = context()
        await rail.before_invoke(ctx)
        await skills.reload_skills()
        entries = {s.name: s for s in skills.get_skills_for_session()}
        assert set(entries) == {"opa-owner", "local"}
        assert "协调会议" in entries["opa-owner"].description
        await rail.before_model_call(ctx)
        assert ctx.inputs.tools == [dict(name="opa_find"), dict(name="read_file")]
        ctx.request_force_finish.assert_not_called()
        # Simulate the host replacing the root list on a catalog refresh.
        skills.skills_dir = [str(tmp_path)]
        skills.clear_skills()
    await rail.before_invoke(context())
    assert len(skills.skills_dir) == 2
    await rail.aclose(timeout=1, grace_timeout=1)
    assert skills.skills_dir == [str(tmp_path)]


@pytest.mark.asyncio
async def test_existing_owner_mount_is_not_owned(monkeypatch):
    root = str(plugin.OPARail().skill_root().joinpath("opa-owner"))
    skills = SkillUseRail(skills_dir=[root])
    rail = attach(monkeypatch, skills)
    await rail.before_invoke(context())
    await rail.aclose(timeout=1, grace_timeout=1)
    assert skills.skills_dir == [root]


@pytest.mark.asyncio
async def test_owner_rebinds_when_the_host_replaces_its_skill_rail(monkeypatch):
    original = SkillUseRail(skills_dir=[])
    rail = attach(monkeypatch, original)
    replacement = SkillUseRail(skills_dir=[])
    rail.agent.find_rail_by_name = lambda name: replacement
    await rail.before_invoke(context())
    assert original.skills_dir == []
    await replacement.reload_skills()
    assert [s.name for s in replacement.skills_meta] == ["opa-owner"]
    await rail.aclose(timeout=1, grace_timeout=1)
    assert replacement.skills_dir == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["missing", "disabled", "shadowed", "stale_session"])
async def test_unavailable_owner_skill_blocks_only_opa(monkeypatch, tmp_path, state):
    if state == "shadowed":
        local_skill(tmp_path, "opa-owner")
    skills = None if state == "missing" else SkillUseRail(
        skills_dir=[str(tmp_path)], disabled_skills=["opa-owner"] if state == "disabled" else [])
    rail = attach(monkeypatch, skills)
    if skills is not None:
        await skills.reload_skills()
    if state == "stale_session":
        baseline = skills.get_skills_for_session()
        assert [s.name for s in baseline] == ["opa-owner"]
        skills.disabled_skills = {"opa-owner"}
        skills.clear_skills()
        await skills.reload_skills()
        monkeypatch.setattr(skills, "get_skills_for_session", lambda session: baseline)
    ctx = context()
    await rail.before_model_call(ctx)
    assert ctx.inputs.tools == [dict(name="read_file")]
    ctx.request_force_finish.assert_not_called()
    await rail.before_tool_call(ctx)
    assert ctx.inputs.tool_result["error"] == "OPA_DENIED"
    assert ctx.extra["_skip_tool"]


@pytest.mark.asyncio
async def test_secretary_has_guide_before_discovery_and_stays_scoped(monkeypatch, tmp_path):
    local_skill(tmp_path, "local")
    skills = SkillUseRail(skills_dir=[str(tmp_path)])
    rail = attach(monkeypatch, skills, "secretary")
    section = rail.agent.system_prompt_builder.add_section.call_args.args[0]
    body = section.content["cn"]
    assert "你是接待秘书" in body and "本端接待范围" in body
    assert "会议预约 · 接待" not in body and "workspace_read" in body
    assert "你为本端主人发起协作" not in body
    for _ in range(2):
        await rail.before_invoke(context())
        await skills.reload_skills()
        assert [s.name for s in skills.get_skills_for_session()] == ["opa-secretary"]
        skills.skills_dir = [str(tmp_path)]
        skills.enabled_skills = set()
    rail.agent.system_prompt_builder.add_section.assert_called_once()


@pytest.mark.asyncio
async def test_secretary_rejects_foreign_persisted_skill(monkeypatch):
    skills = SkillUseRail(skills_dir=[])
    rail = attach(monkeypatch, skills, "secretary")
    rail.agent.prompt_attachment_manager = Mock()
    rail.agent.prompt_attachment_manager.bind_context.return_value.clear_section = AsyncMock()
    monkeypatch.setattr(skills, "get_skills_for_session", lambda session: [NS(name="opa-owner")])
    ctx = context()
    await rail.before_model_call(ctx)
    assert ctx.inputs.tools == []
    ctx.request_force_finish.assert_called_once_with({"output": "OPA_DENIED", "result_type": "answer"})
