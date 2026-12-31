"""Resolve the selected pair of host checkouts and isolated interpreters."""
import os
from pathlib import Path
import secrets
import subprocess
import sys

from release_profile import PROFILE
import host_versions
from lifecycle import available_ports, wait_until, listening, stop, stop_manual

import opa_layout as layout

WORKSPACE = layout.ROOT
ACCEPTANCE_ROOT = layout.host_home()
PLUGIN_SOURCE = PROFILE.source if PROFILE else layout.GATEWAY / "src/opa_gateway_plugins"
NATIVE_ROOT = ACCEPTANCE_ROOT / f".test-runtime/jiuwenswarm-{host_versions.SWARM_VERSION}"
VARIANT = "native"
GATEWAY_ROOT = Path(os.environ.get("OPA_GATEWAY_ROOT") or ACCEPTANCE_ROOT / f".test-runtime/gateway-{VARIANT}-{host_versions.GATEWAY_REVISION}").resolve()


def workswarm_executable(component):
    suffix = ".exe" if sys.platform == "win32" else ""
    if component == "gateway":
        return Path(sys.executable).with_name(f"agent-gateway{suffix}")
    if PROFILE:
        return PROFILE.worker.with_name(f"jiuwenswarm-{component}{suffix}")
    directory = "Scripts" if sys.platform == "win32" else "bin"
    return ACCEPTANCE_ROOT / f".test-runtime/worker-{host_versions.SWARM_VERSION}" / directory / f"jiuwenswarm-{component}{suffix}"


def check_gateway_sources():
    if PROFILE:
        PROFILE.validate()
        if GATEWAY_ROOT != PROFILE.gateway or Path(sys.executable).absolute() != Path(PROFILE.info["gateway_python"]).absolute():
            raise ValueError("Use the Gateway root and interpreter from the verified ZIP installation")
    checker = Path(__file__).with_name("check_source_origin.py")
    worker = workswarm_executable("agentserver").with_name(Path(sys.executable).name)
    for interpreter in (sys.executable, worker):
        result = subprocess.run(
            [str(interpreter), "-I", "-B", str(checker), str(GATEWAY_ROOT),
             *([str(PROFILE.home)] if PROFILE else []), *(["--worker"] if interpreter == worker else [])],
            capture_output=True, text=True, check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"Cannot verify Gateway in {interpreter}")


def gateway_environment(workspace, registry_port, agent_port, gateway_port, web_port, send, *, live_registry=None):
    import yaml

    data_dir = Path(live_registry["data_dir"]) / workspace.name if live_registry else workspace / "data"
    config = workspace / "config"
    config.mkdir(parents=True, exist_ok=True)
    options = {"enabled": True, "organization_center_url": f"http://127.0.0.1:{registry_port}",
               "accounts": {"tui": secrets.token_hex(24)}, "send": send}
    if live_registry is not None:
        options["organization_center_url"] = live_registry["url"]
        options["organization_center_ca_file"] = live_registry["ca_file"]
        options["managed_bindings"] = {workspace.name: {
            "organization": live_registry["organization"],
        }}
    elif send.get("peers"):
        options["test_fixtures"] = True
        options["managed_bindings"] = {workspace.name: {"organization": "local-test"}}
    (config / "config-gateway.yaml").write_text(
        yaml.safe_dump({"gateway": {"opa_local_integration": options}}), encoding="utf-8",
    )
    env = dict(os.environ, AGENT_GATEWAY_HOME=str(workspace), AGENT_GATEWAY_CONFIG_DIR=str(config),
                AGENT_GATEWAY_DATA_DIR=str(data_dir), JIUWENSWARM_DATA_DIR=str(data_dir),
                JIUWENSWARM_HOME=str(workspace),
                AGENT_SERVER_HOST="127.0.0.1", AGENT_SERVER_PORT=str(agent_port),
                GATEWAY_HOST="127.0.0.1", GATEWAY_PORT=str(gateway_port), WEB_PORT=str(web_port),
                JIUWENSWARM_CONFIG_URL="off", PYTHONIOENCODING="utf-8")
    env.setdefault("GATEWAY_WEB_READY_TIMEOUT_SECONDS", "95")
    if PROFILE:
        env["PYTHONPATH"] = PROFILE.paths("gateway")
    elif send.get("peers") or send.get("relay_url"):
        env["PYTHONPATH"] = os.pathsep.join(map(str, (
            GATEWAY_ROOT, layout.SERVICE / "src", layout.COMMON / "src", PLUGIN_SOURCE.parent,
        )))
    if live_registry is not None:
        env.update(OPA_TEST_SIGNING_PUBLIC_KEY=live_registry["public_key"],
                   OPA_TEST_REGISTRY_URL=live_registry["url"], OPA_TEST_ORG=live_registry["organization"])
    return env
