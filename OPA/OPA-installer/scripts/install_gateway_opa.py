"""Install Gateway with the packages from the configured source layout."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_versions


import opa_layout as layout

OPA_PROJECTS = {
    layout.SERVICE: "openjiuwen-opa-service",
    layout.GATEWAY: "openjiuwen-opa-gateway-plugins",
    layout.COMMON: "openjiuwen-opa-tool-common",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, default=Path.cwd(), help="Target Gateway checkout (default: current directory)")
    parser.add_argument("--update-lock", action="store_true", help="Resolve and refresh uv.lock before syncing")
    parser.add_argument("--dev", action="store_true", help="Install Gateway test dependencies")
    parser.add_argument("--offline", action="store_true", help="Use only the existing uv cache")
    args = parser.parse_args()

    root = args.gateway.resolve()
    if not (root / "pyproject.toml").is_file():
        parser.error(f"Missing Gateway pyproject.toml in {root}")

    try:
        pair = host_versions.check_host("gateway", root)
    except ValueError as error:
        parser.error(str(error))

    uv = shutil.which("uv")
    if uv is None:
        parser.error("uv is required on PATH")

    for directory, name in OPA_PROJECTS.items():
        manifest = directory / "pyproject.toml"
        if not manifest.is_file():
            parser.error(f"Missing {manifest}.")
        with manifest.open("rb") as stream:
            project = tomllib.load(stream).get("project", {})
        if project.get("name") != name:
            parser.error(f"{manifest} must define the {name} project")

    offline = ["--offline"] if args.offline else []
    if args.update_lock and not pair["gateway"]["locked"]:
        parser.error("Native Gateway must keep its original lockfile")
    if args.update_lock:
        result = subprocess.run([uv, "lock", *offline], cwd=root, check=False)
        if result.returncode:
            return result.returncode

    python = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    direct = not pair["gateway"]["locked"]
    if direct:
        # The newer checkout ships a stale uv.lock. Leave it intact.
        if not python.is_file():
            result = subprocess.run([uv, "venv", "--python", "3.12", *offline, ".venv"], cwd=root, check=False)
            if result.returncode:
                return result.returncode
    else:
        group = ["--group", "dev"] if args.dev else ["--no-dev"]
        result = subprocess.run([uv, "sync", "--locked", *group, *offline], cwd=root, check=False)
        if result.returncode:
            return result.returncode

    command = [uv, "pip", "install", "--python", str(python), "--no-sources", *offline]
    if direct:
        command.extend(["-e", str(root)])
        if args.dev:
            command.extend(["--group", "dev"])
    for directory in OPA_PROJECTS:
        command.extend(["-e", str(directory)])
    result = subprocess.run(command, cwd=root, check=False)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
