"""Worker installation must not depend on a Gateway package or an editable checkout."""
from pathlib import Path
import subprocess
import sys

SRC = Path(__file__).resolve().parents[1] / "src"


def test_standalone_worker_resources(tmp_path):
    # Ignore all .pth files and environment overrides, including the local acceptance setup.
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c", """
from importlib.resources import files
import json
import sys
sys.path[:0] = sys.argv[1:]
from opa_tool import load_skill
from opa_tool.install_owner import plugin_files
from opa_tool.collaboration.bindings import Bindings
from opa_tool_common.collaboration.resource_call import OPTIONS
assert load_skill() and len(OPTIONS) == 2
assert not hasattr(Bindings, "activate")
assert not hasattr(Bindings, "permission")
worker = files("opa_tool.jiuwenswarm")
for name in ("owner", "skill", "collaboration"):
    assert (worker / name / "manifest.json").is_file()
assert (worker / "agent_extensions" / "opa_bindings" / "extension.yaml").is_file()
for role in ("owner", "secretary"):
    manifest = json.loads(plugin_files(role)["manifest.json"])
    assert manifest["id"] == "opa-collaboration-" + role
    assert (files("opa_tool") / "skills" / "extended" / ("opa-" + role) / "SKILL.md").is_file()
""", str(SRC), str(SRC.parents[1] / "common/src")], cwd=tmp_path, check=True, timeout=20)
