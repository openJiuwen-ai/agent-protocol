"""Only render the common collaboration rules for the two trusted roles."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
ROLES = {
    "owner": ("主人", "联系组织内同事、按姓名或职责找人、协调会议和共同空档、委托他人办事、跟进或结束 OPA 任务时，先读取本 Skill 再使用 opa_* 工具。新委托不继承历史选择。明确跟进却忘记任务号时用 opa_task() 列任务，无需搜索本地文件。普通问答、个人事务和仅起草无需加载。"),
    "secretary": ("秘书", "根据可信接待绑定处理本轮来件、补问、请示和正式答复。"),
}


def sections(file, first):
    parts = re.split(r"^## ([^\n]+)\n", file.read_text(encoding="utf8").strip(), flags=re.M)
    if parts[0] or parts[1::2] != [first, "主人", "秘书"] or not all(p.strip() for p in parts[2::2]):
        raise ValueError("Missing or malformed role sections in " + file.name)
    return {key: value.strip() for key, value in zip(parts[1::2], parts[2::2])}


def render(role, allowed=()):
    if role not in ROLES or allowed not in ((), []):
        raise ValueError("Only the built-in role is supported")
    label = ROLES[role][0]
    base = sections(ROOT / "base.md", "通用")
    text = [base["通用"], base[label]]
    return "\n\n".join(text)


def document(role, allowed=()):
    if role not in ROLES:
        raise ValueError("Unknown role")
    header = f"---\nname: opa-{role}\ndescription: {ROLES[role][1]}\n---\n\n"
    return header + render(role, allowed) + "\n"


def build():
    root = ROOT.parent / "src/opa_tool/skills/extended"
    for role in ROLES:
        path = root / ("opa-" + role) / "SKILL.md"
        path.write_text(document(role), encoding="utf8")


if __name__ == "__main__":
    build()
