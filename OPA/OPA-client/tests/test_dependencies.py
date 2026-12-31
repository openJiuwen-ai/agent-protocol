"""Runtime modules must never depend on a sibling host or plugin package."""
import ast
from pathlib import Path
import tomllib

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = {"agent_gateway", "opa_gateway_plugins", "opa_service", "opa_peer"}
WORKER = {"jiuwenswarm", "opa_tool", "opa_plugin", "opa_owner_plugin"}


def test_import_boundaries():
    for role, forbidden in (("common", GATEWAY | WORKER), ("worker", GATEWAY), ("gateway", WORKER)):
        for path in (ROOT / role / "src").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    names = [node.module]
                else:
                    continue
                assert not {name.split(".")[0] for name in names} & forbidden, (path, node.lineno)


def test_distribution_boundaries():
    def project(role):
        return tomllib.loads((ROOT / role / "pyproject.toml").read_text("utf8"))["project"]

    common = project("common")
    required = common["name"] + "==" + common["version"]
    for role, other in (("worker", "gateway"), ("gateway", "worker")):
        deps = project(role)["dependencies"]
        assert required in deps
        assert not any(d.split("==")[0] == project(other)["name"] for d in deps + common["dependencies"])
