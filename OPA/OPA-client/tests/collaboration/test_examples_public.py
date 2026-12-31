"""Verify the public examples without using deployment credentials or a real account."""
import re
import runpy
import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest

from opa_gateway_plugins.workspace import inspect_folder

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
EXPORT = runpy.run_path(str(EXAMPLES / "export_public.py"))


def test_export_is_self_contained(tmp_path):
    dest = tmp_path / "public.zip"
    EXPORT["export"](dest)
    with ZipFile(dest) as archive:
        names = set(archive.namelist())
        assert not any("demo.md" in name or name.endswith((".db", ".py")) for name in names)
        assert len(names) == 27
        for item in names:
            if item.endswith("/README.md"):
                for link in re.findall(r"\]\(([^)]+)\)", archive.read(item).decode()):
                    if "://" in link or link.startswith("#"):
                        continue
                    target = (tmp_path / item).parent / link.split("#")[0]
                    assert target.resolve().relative_to(tmp_path.resolve()).as_posix() in names

        for case, roles in (("meeting", ("alice", "bob", "carol")), ("budget-qa", ("alice", "bob"))):
            for role in roles:
                root = f"examples/{case}/{role}/"
                personal = (tmp_path / (case + "-" + role)).resolve()
                for item in names:
                    if item.startswith(root):
                        path = personal / item[len(root):]
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(archive.read(item))
                plan = inspect_folder(personal / "workspace")
                assert (personal / "policy.yaml").is_file()
                assert "policy.yaml" not in plan["pins"]
                assert set(plan["tools"]) == ({"calendar"} if case == "meeting" else set())


@pytest.mark.parametrize("leaf, extra", [
    ("meeting/alice/workspace/playbooks/meeting-owner.md", "contact@nonpublic.example"),
    ("budget-qa/bob/workspace/materials/budget-2026.md", "access_token = fake"),
    ("meeting/carol/policy.yaml", "password: placeholder"),
])
def test_block_contaminated_exports(tmp_path, leaf, extra):
    root = (tmp_path / "examples").resolve()
    for name in EXPORT["approved"]():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(EXAMPLES / name, root / name)
    (root / "meeting/demo.md").write_text("internal only", encoding="utf-8")
    assert "meeting/demo.md" not in EXPORT["collect"](root)
    with (root / leaf).open("a", encoding="utf-8") as f:
        f.write("\n" + extra)
    with pytest.raises(ValueError, match="Private material"):
        EXPORT["collect"](root)
