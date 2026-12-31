"""The checked-in plugin files must match the reviewed, role-scoped sources."""
from pathlib import Path
import runpy

import pytest


TOOL = Path(__file__).resolve().parents[1]
GUIDES = runpy.run_path(str(TOOL / "skill-source/render.py"))


@pytest.mark.parametrize("role", ["owner", "secretary"])
def test_role_skill_selects_only_its_own_sections(role):
    render = GUIDES["render"]
    base = render(role)
    root = TOOL / "src/opa_tool/skills/extended"
    assert (root / ("opa-" + role) / "SKILL.md").read_text(encoding="utf8") == GUIDES["document"](role)
    assert "按交付目标选流程" not in base
    assert ("不轮询" in base) == (role == "owner")
    assert ("审批说明" in base) == (role == "secretary")
    assert ("不构成可续答的补问" in base) == (role == "owner")
    assert ("不要把补问改成 final" in base) == (role == "secretary")
    assert "workspace_read" in base and "workspace_tool" in base
    assert "agent_id" in base and "profile_id" in base and "cardName" not in base
    assert "opa_calendar" not in base and "会议预约 ·" not in base
    assert not (TOOL / "skill-source/playbooks").exists()


def test_task_isolation_and_recovery_are_generic():
    owner, secretary = (GUIDES["document"](role) for role in ("owner", "secretary"))
    for text in ("新委托不继承历史选择", "长期记忆", "跨会话可查不可续", "查询进度不授权重发",
                 "submitted、working 或 waiting"):
        assert text in owner
    for text in ("accepted 或 duplicate", "ask 为 input_required", "final 为 completed",
                 "error.code", "error.detail", "retryable=false", "status=timed_out", "may_request_once=true"):
        assert text in secretary and text not in owner
    for text in ("参会", "日历", "source_ref", "meeting-secretary", "tool_id=\"calendar\""):
        assert text not in owner + secretary


@pytest.mark.parametrize("role,books", [
    ("admin", ()), ("owner", ("../private",)), ("owner", ("meeting", "meeting")),
    ("secretary", "delegation"),
])
def test_reject_unknown_roles_or_scenes(role, books):
    with pytest.raises(ValueError):
        GUIDES["render"](role, books)
