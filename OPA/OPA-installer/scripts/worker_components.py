"""Worker environment and non-destructive component installation."""
from hashlib import sha256
import json
import os
import subprocess
import sys
from pathlib import Path

import host_environment as hosts
from lifecycle import configure_model


def extension_environment(swarm_home):
    data = swarm_home / "data"
    return {
        "EXTENSION_INSTALL_DIR": str(data / "extension_pkgs"),
        "EXTENSION_DATA_DIR": str(data / "extension"),
        "EXTENSION_STORE_DIR": str(data / "extension" / "store"),
        "EXTENSION_STATE_DIR": str(data / "extension" / "state"),
    }


TOOL_SKILLS = (hosts.PROFILE.bundle / "worker/skills" if hosts.PROFILE
               else hosts.layout.WORKER / "src/opa_tool/skills")


def install_tool_skills(home):
    """Expose every OPA guide in the native library before Worker startup."""
    data = home / "data"
    agent = data / "profile/agent"
    if not agent.is_dir():
        agent = data / "agent"  # Fresh profiles migrate this directory on first boot.
    library = agent / "workspace/skills"
    names = []
    for source in sorted(TOOL_SKILLS.rglob("SKILL.md")):
        relative = source.parent.relative_to(TOOL_SKILLS)
        name = "-".join(reversed(relative.parts))
        content = source.read_text(encoding="utf-8")
        header = f"---\nname: {relative.name}\n"
        if not content.startswith(header) or name in names:
            raise ValueError(f"Invalid or duplicate Skill name in {source}")
        names.append(name)
        payload = (f"---\nname: {name}\n" + content[len(header):]).encode()
        folder = library / name
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "SKILL.md"
        marker = folder / ".opa-tool.sha256"
        if folder.resolve().parent != library.resolve() or target.is_symlink() or marker.is_symlink():
            raise ValueError(f"Unexpected Skill link in {folder}")
        if target.exists():
            current = target.read_bytes()
            if current == payload:
                continue
            if not marker.exists() or marker.read_text() != sha256(current).hexdigest():
                raise ValueError(f"Preserving locally modified Skill at {target}")
        target.write_bytes(payload)
        marker.write_text(sha256(payload).hexdigest(), encoding="ascii")
    if not names:
        raise FileNotFoundError(f"No OPA Skills in {TOOL_SKILLS}")
    print(f"OPA Skills in {library}: {', '.join(names)}", flush=True)


def swarm_environment(home, model, token, *, grants, password_env=None, install_skills=True):
    if install_skills:
        install_tool_skills(home)
    env = dict(
        os.environ, **extension_environment(home),
        JIUWENSWARM_HOME=str(home), JIUWENSWARM_DATA_DIR=str(home / "data"),
        AGENT_SERVER_HOST="127.0.0.1", JIUWENSWARM_CONFIG_URL="off", JIUWENSWARM_DATA_LAYOUT="legacy",
    )
    configure_model(home, env, model)
    for key in ("AGENT_GATEWAY_HOME", "AGENT_GATEWAY_DATA_DIR", "AGENT_GATEWAY_CONFIG_DIR"):
        env.pop(key, None)
    if password_env:
        env.pop(password_env, None)
    if token:
        env.update(OPA_SECRETARY_FILE_GRANTS=json.dumps(grants), JIUWENSWARM_FRONT_EXTENSION="opa-owner",
                   JIUWENSWARM_GATEWAY_INTERNAL_TOKEN=token)
    return env


def personal_worker_path(paths):
    from lifecycle import worker_gateway
    commit = hosts.host_versions.CURRENT["gateway"]["worker_dependency"]
    default = hosts.ACCEPTANCE_ROOT / ".test-runtime" / ("worker-gateway-" + commit[:9])
    if hosts.PROFILE:
        info = hosts.PROFILE.info
        if not info.get("personal_web") or info.get("worker_dependency") != commit:
            raise ValueError("Prepare the personal Web profile with setup.ps1 -DependenciesOnly")
        root = info["worker_gateway_root"]
    else:
        root = os.getenv("OPA_WORKER_GATEWAY_ROOT") or default
        if not Path(root).is_dir():
            raise ValueError("Prepare the Worker SDK with bash scripts/setup.sh")
    return os.pathsep.join([worker_gateway(root, commit), paths])


def worker_package():
    if hosts.PROFILE:
        return hosts.PROFILE.home / "instance/worker/lib/opa_tool"
    return hosts.layout.WORKER / "src/opa_tool"


def check_personal_worker(home):
    """Verify the deployed Work package directly, without a separate version file."""
    source = worker_package() / "jiuwenswarm/collaboration"
    manifest = json.loads((source / "manifest.json").read_bytes())
    local = home / "data/profile/agent/workspace/plugins/plugin_packages/local" / manifest["id"]
    try:
        installed = json.loads((local / "manifest.json").read_bytes())
        entry = (local / "extended.py").read_bytes()
    except (OSError, ValueError) as exc:
        raise ValueError("Install the personal Web Worker first with --install-opa-plugins") from exc
    if installed != manifest or entry.splitlines() != (source / "extended.py").read_bytes().splitlines():
        raise ValueError("Worker package differs from this installation; choose a fresh --swarm-user")


def install(component, home, native_root, *, personal_web=False):
    (home / "data/profile/agent").mkdir(parents=True, exist_ok=True)
    target = home / "opa-extensions"
    if component == "skills":
        install_tool_skills(home)
    elif component == "worker":
        python = hosts.workswarm_executable("agentserver").with_name(Path(sys.executable).name)
        env = dict(os.environ, **extension_environment(home), JIUWENSWARM_HOME=str(home),
                   JIUWENSWARM_DATA_DIR=str(home / "data"), JIUWENSWARM_DATA_LAYOUT="legacy",
                   JIUWENSWARM_CONFIG_URL="off",
                   PYTHONPATH=hosts.PROFILE.paths("worker") if hosts.PROFILE else str(native_root))
        if not hosts.PROFILE and personal_web:
            env["PYTHONPATH"] = os.pathsep.join([str(native_root), str(hosts.layout.COMMON / "src"),
                                                str(hosts.layout.WORKER / "src")])
        if personal_web:
            env["PYTHONPATH"] = personal_worker_path(env["PYTHONPATH"])
            subprocess.run([str(python), "-B", "-c",
                            "import jiuwenswarm.enterprise.capabilities.experts.request_packages"],
                           env=env, check=True, timeout=30)
        command = [str(python), "-m", "opa_tool.install_owner"]
        if personal_web:
            command.append("--collaboration")
        subprocess.run(command, env=env, check=True, timeout=300)
    elif component == "gateway":
        if not (target / "applications/opa/extension.yaml").is_file():
            if hosts.PROFILE:
                hosts.PROFILE.validate()
                hosts.PROFILE.stage(target)
            else:
                from install_gateway_extensions import stage
                stage(hosts.GATEWAY_ROOT, target)
        else:
            print(f"Reusing existing Gateway extension in {target}", flush=True)
            return
    elif component == "web":
        app = target / "applications/opa/extension.py"
        if not app.is_file():
            raise ValueError("Install gateway before web or add --deploy-opa-extension")
        original = hosts.PLUGIN_SOURCE / "gateway_app/extension.py"
        plugin = hosts.PLUGIN_SOURCE / "web_owner_extension.py"
        if app.read_bytes() not in (original.read_bytes(), plugin.read_bytes()):
            raise ValueError("Refusing to overwrite a modified Gateway application")
        if not (home / "opa-web/extension.yaml").is_file():
            from instances import stage_owner_page
            stage_owner_page(home / "opa-web")
    else:
        raise ValueError(f"Unknown component: {component}")
    print(f"Installed {component} in {home}", flush=True)
