"""The service must run independently of any Gateway or Worker installation."""
import ast
from pathlib import Path
import subprocess
import sys
import sysconfig
import tomllib


SERVICE = Path(__file__).resolve().parents[1]
HOSTS = {"opa_peer", "agent_gateway", "jiuwenswarm", "e2a", "opa_gateway_plugins", "opa_tool", "opa_tool_common"}


def test_no_host_imports_or_dependencies():
    for path in (SERVICE / "src/opa_service").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf8"))):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules = [node.module]
            else:
                continue
            for module in modules:
                assert module.split(".")[0] not in HOSTS, (path, node.lineno, module)
    project = tomllib.loads((SERVICE / "pyproject.toml").read_text("utf8"))["project"]
    for dep in project["dependencies"]:
        name = dep.lower().replace("-", "_")
        assert not any(host in name for host in HOSTS), dep


def test_import_service_without_host_or_editable_installs():
    paths = [SERVICE / "src",
             sysconfig.get_path("purelib"), sysconfig.get_path("platlib")]
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c", """
import sys
class BlockHosts:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in blocked:
            raise AssertionError(fullname)

blocked = set(sys.argv[1].split(","))
sys.meta_path.insert(0, BlockHosts())
sys.path.extend(sys.argv[2:])
from opa_service import legacy, service
from opa_service.communication import OPATransport
from opa_service.core import assembly, frame, relay, runtime
""", ",".join(HOSTS), *map(str, paths)], check=True)
