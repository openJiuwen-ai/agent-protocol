"""Install host dependencies and expose OPA Python sources without building OPA locally."""
import argparse
from pathlib import Path
import subprocess
import sys
import sysconfig
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opa_layout as layout


def install(gateway, overrides, worker):
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run in the isolated acceptance environment")
    root = layout.host_home()
    projects = layout.WORKER_PROJECTS if worker else layout.GATEWAY_PROJECTS
    metadata = [tomllib.loads((p / "pyproject.toml").read_text("utf-8"))["project"] for p in projects]
    local = {p["name"] + "==" + p["version"] for p in metadata}
    dependencies = [d for p in metadata for d in p["dependencies"] if d not in local]
    if worker:
        dependencies.extend(["-e", str(worker)])
    else:
        dependencies.extend(["-r", str(root / "requirements.txt")])
    subprocess.run(["uv", "--no-config", "pip", "install", "--python", sys.executable, "--no-sources",
                    "--overrides", str(overrides), "-e", str(gateway), *dependencies], check=True)
    paths = Path(sysconfig.get_path("purelib")) / "opa_acceptance.pth"
    paths.write_text("".join(str(p / "src") + "\n" for p in projects), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--overrides", type=Path, required=True)
    parser.add_argument("--worker", type=Path)
    install(**vars(parser.parse_args()))
