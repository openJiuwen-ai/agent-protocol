"""Exercise the signed installer and native host loaders without launch.py."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from scripts import opa_layout

pytestmark = pytest.mark.skipif(not os.getenv("OPA_BUNDLE"), reason="requires an extracted release")


def invoke(cmd, root, *, fail=False):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("OPA_", "PYTHONPATH", "AGENT_GATEWAY_", "JIUWENSWARM_", "EXTENSION_"))}
    env.update(AGENT_GATEWAY_CONFIG_DIR=str(root / "data/config"), AGENT_GATEWAY_DATA_DIR=str(root / "data"),
               APP_DIR=str(root / "external"), EXTENSION_INSTALL_DIR="shared", OPA_INSTANCE_PASSWORD="test-only")
    result = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, errors="replace", timeout=150)
    assert (result.returncode != 0) == fail, result.stdout + result.stderr
    return result.stdout + result.stderr


@pytest.fixture
def native(tmp_path):
    config = tmp_path / "data/config/config-gateway.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("""# Keep host comments and placeholders
extensions:
  enabled: [Notes]
  extension_dirs: '${APP_DIR};other'
  install_dir: ${EXTENSION_INSTALL_DIR:-extension_pkgs}
  gateway:
    enabled: true
    upload: {max_items: 20}
gateway:
  agent_client: {type: websocket, agent_namespace: personal}
  custom_key: unchanged
channels:
  custom: {enabled: true}
""", encoding="utf8")
    app = tmp_path / "external/notes"
    app.mkdir(parents=True)
    (app / "extension.yaml").write_text("name: Notes\nid: notes\nrequires_sdk: false\n", encoding="utf8")
    (app / "extension.py").write_text("""
from agent_gateway.extensions.sdk.application_plugin import ApplicationPluginExtension
class Notes(ApplicationPluginExtension):
    plugin_id = 'notes'
    async def initialize(self, config): pass
    async def shutdown(self): pass
async def register_extensions(registry):
    plugin = Notes()
    registry.register_application_plugin(plugin)
    return [plugin]
""", encoding="utf8")
    v2 = tmp_path / "data/shared/old.notes/1.0.0"
    v2.mkdir(parents=True)
    (v2 / "manifest.json").write_text(json.dumps(dict(schemaVersion=1, package_type="extension",
        package=dict(id="old.notes", version="1.0.0", domain="gateway"),
        extensions=[dict(id="notes", runtime="backend", module="extension.py")],
        display={"name": {"en": "Notes"}})), encoding="utf8")
    (v2 / "extension.py").write_text("""
from agent_gateway.extensions_v2.models import EVENT_GATEWAY_REQUEST
class Notes:
    def register(self, registrar):
        registrar.register_event_handler(EVENT_GATEWAY_REQUEST, self.request)
    async def request(self, req, ops): pass
def create_extension():
    return Notes()
""", encoding="utf8")
    args = [sys.executable, "-I", "-B", str(Path(os.environ["OPA_BUNDLE"]) / "install.py"),
            "--publisher", os.environ["OPA_PUBLISHER"], "--target", "gateway", "--home", "addon",
            "--gateway-root", os.environ["OPA_GATEWAY_ROOT"], "--gateway-python", sys.executable,
            "--existing-config", "data/config/config-gateway.yaml", "--account", "alice", "--agent", "desk"]
    return config, args


# Load the V2 package first, without source checkouts on the import path.
NATIVE = """
import asyncio, logging, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1]]
sys.path[:] = [p for p in sys.path if not any((Path(p) / m).is_dir()
              for m in ('opa_service', 'opa_gateway_plugins', 'opa_tool_common'))]
from agent_gateway.extensions.manager import ExtensionManager
from agent_gateway.extensions.registry import ExtensionRegistry
from agent_gateway.extensions_v2.loader import load_gateway_packages
from agent_gateway.extensions_v2.config import load_gateway_config
from agent_gateway.common.config import get_config
async def test():
    cfg = get_config()
    registry = ExtensionRegistry(None, cfg, logging.getLogger('opa'), callback_framework_factory=lambda: None)
    manager = ExtensionManager(registry)
    packages = load_gateway_packages(load_gateway_config(cfg).install_dir)
    assert {p.package_id: len(p.handlers) for p in packages} == {'old.notes': 1, 'gateway.opa': 3}
    await manager.load_all_extensions()
    assert registry.get_application_plugin("notes")
    app = registry.get_application_plugin("opa")
    assert app and registry.get_agent_server_client_extension() is app
    assert app.runtime.registry_transport
    for name in ('opa_gateway_plugins','opa_service','opa_tool_common'):
        assert Path(__import__(name).__file__).is_relative_to(Path.cwd() / 'addon/gateway/lib')
    await manager.shutdown_all_extensions()
    await registry.aclose()
asyncio.run(test())
"""


def test_incremental_install_load_and_restore(tmp_path, native):
    config, args = native
    original = config.read_bytes()
    existing = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p != config}
    assert "Dry run OK" in invoke(args + ["--dry-run"], tmp_path)
    assert config.read_bytes() == original and not (tmp_path / "addon").exists()
    assert not (tmp_path / "data/shared/gateway.opa").exists()
    invoke(args, tmp_path)
    merged = config.read_bytes()
    cfg = yaml.safe_load(merged)
    assert b"# Keep host comments" in merged
    assert cfg["extensions"]["extension_dirs"].startswith("${APP_DIR};other;")
    assert cfg["extensions"]["install_dir"] == "${EXTENSION_INSTALL_DIR:-extension_pkgs}"
    assert cfg["extensions"]["enabled"] == ["Notes", "OPA"]
    assert cfg["gateway"]["agent_client"] == dict(type="opa", agent_namespace="personal")
    assert cfg["channels"]["custom"]["enabled"]
    assert not (tmp_path / "addon/worker").exists()
    invoke([sys.executable, "-I", "-B", "-c", NATIVE, os.environ["OPA_GATEWAY_ROOT"]], tmp_path)
    invoke(args, tmp_path, fail=True)
    assert config.read_bytes() == merged
    invoke(args + ["--uninstall"], tmp_path)
    assert config.read_bytes() == original
    assert not (tmp_path / "data/shared/gateway.opa").exists()
    assert all(p.read_bytes() == data for p, data in existing.items())


def test_uninstall_preserves_edits(tmp_path, native):
    config, args = native
    invoke(args, tmp_path)
    new = config.read_bytes().replace(b"unchanged", b"new-value")
    new = new.replace(b";other;", b";other;later;").replace(b"Notes, OPA", b"Notes, OPA, Calendar")
    config.write_bytes(new.replace(b"alice", b"renamed"))
    invoke(args + ["--uninstall"], tmp_path, fail=True)
    assert (tmp_path / "data/shared/gateway.opa").exists()
    config.write_bytes(new)
    invoke(args + ["--uninstall"], tmp_path)
    cfg = yaml.safe_load(config.read_bytes())
    assert cfg["gateway"]["custom_key"] == "new-value"
    assert cfg["extensions"]["extension_dirs"].endswith(";other;later")
    assert cfg["extensions"]["enabled"] == ["Notes", "Calendar"]
    assert cfg["gateway"]["agent_client"]["type"] == "websocket"
    assert "opa_local_integration" not in cfg["gateway"]


@pytest.mark.parametrize("conflict", ["client", "duplicate", "disabled", "basic", "package"])
def test_preflight_conflicts(tmp_path, native, conflict):
    config, args = native
    if conflict == "client":
        config.write_bytes(config.read_bytes().replace(b"websocket", b"agentos_router"))
    elif conflict == "duplicate":
        (tmp_path / "external/notes/extension.yaml").write_text("id: opa\n")
    elif conflict == "disabled":
        config.write_bytes(config.read_bytes().replace(b"enabled: true", b"enabled: false"))
    elif conflict == "basic":
        config.write_bytes(config.read_bytes() + b"peer: {mode: basic}\n")
    elif conflict == "package":
        (tmp_path / "data/shared/gateway.opa").mkdir()
    original = config.read_bytes()
    invoke(args, tmp_path, fail=True)
    assert config.read_bytes() == original and not (tmp_path / "addon").exists()
    assert not list(config.parent.glob(".opa-backup-*"))


def test_original_gateway_command(tmp_path, native, monkeypatch):
    """Unmodified Gateway CLI, disposable TLS Center/Relay and AgentServer ack."""
    import asyncio
    import importlib.util
    import socket
    import psutil
    import ssl
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    config, args = native
    args[-1] = "alice-work"
    invoke(args, tmp_path)
    addon = tmp_path / "addon/gateway"
    monkeypatch.syspath_prepend(str(addon / "vendor"))
    monkeypatch.syspath_prepend(str(addon / "lib"))
    fixture = opa_layout.SERVICE / "tests/fixtures/network.py"
    spec = importlib.util.spec_from_file_location("network_fixture", fixture)
    net = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(net)
    net.peer = lambda request: "gw-a"
    center = net.NetworkFixture()
    center.agents, center.calls = {net.A: "gw-a"}, []
    center.keys, center.cards, center.connections, center.fail_next = {}, {}, {}, False
    net.certificate(tmp_path, "server", net.certificate(tmp_path, "ca"))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(str(tmp_path / "server"), str(tmp_path / "server.key"))

    agent_connected = asyncio.Event()

    async def ack(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json(dict(type="event", event="connection.ack", payload=dict(readiness="AGENT_READY")))
        agent_connected.set()
        async for _ in ws:
            pass
        return ws

    async def smoke():
        worker = web.Application()
        worker.router.add_get("/{path:.*}", ack)
        registry = web.Application()
        registry.router.add_post("/opa/v1/center", center.rpc)
        registry.router.add_get("/opa/v1/relay", center.relay)
        server = TestServer(registry)
        agent = TestServer(worker)
        await server.start_server(ssl=tls)
        await agent.start_server()
        data = config.read_bytes()
        try:
            cfg = yaml.safe_load(data)
            opa = cfg["gateway"]["opa_local_integration"]
            opa["organization"] = opa["managed_bindings"]["alice"]["organization"] = "example.org"
            opa["organization_center_url"] = f"https://127.0.0.1:{server.port}/opa/v1/center"
            opa["send"]["relay_url"] = f"wss://127.0.0.1:{server.port}/opa/v1/relay"
            opa["organization_center_ca_file"] = opa["send"]["relay_ca_file"] = str(tmp_path / "ca")
            config.write_text(json.dumps(cfg), encoding="utf8")
            env = {k:v for k,v in os.environ.items() if not k.startswith(
                ("OPA_", "AGENT_", "GATEWAY_", "JIUWENSWARM_", "EXTENSION_", "PYTHONPATH", "WEB_"))}
            with socket.socket() as first, socket.socket() as second:
                for sock in (first, second):
                    sock.bind(("127.0.0.1", 0))
                backend, tui = first.getsockname()[1], second.getsockname()[1]
            env.update(AGENT_GATEWAY_CONFIG_DIR=str(config.parent), AGENT_GATEWAY_DATA_DIR=str(tmp_path / "data"),
                       AGENT_GATEWAY_HOME=str(tmp_path), AGENT_SERVER_PORT=str(agent.port),
                       GATEWAY_PORT=str(tui), WEB_PORT=str(backend), EXTENSION_INSTALL_DIR="shared",
                       APP_DIR=str(tmp_path / "external"), OPA_INSTANCE_PASSWORD="test-only")
            log = tmp_path / "native.log"
            with log.open("wb") as stream:
                proc = subprocess.Popen([sys.executable, "-B", "-m", "agent_gateway.app_gateway"],
                                        cwd=os.environ["OPA_GATEWAY_ROOT"], env=env, stdout=stream,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                try:
                    # Gateway still loads Web services after the AgentServer handshake.
                    # Start the 45s registration window at its first Center RPC.
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + 120
                    while proc.poll() is None and not center.calls and loop.time() < deadline:
                        await asyncio.sleep(.3)
                    assert agent_connected.is_set() and center.calls, log.read_text("utf8", errors="replace")[-2300:]
                    deadline = loop.time() + 45
                    while proc.poll() is None and loop.time() < deadline:
                        if ("gw-a" in center.connections and net.A in center.cards
                                and any(m == "ReportHeartbeat" for m, _, _ in center.calls)):
                            break
                        await asyncio.sleep(.3)
                    assert proc.poll() is None and "gw-a" in center.connections and net.A in center.cards, (
                        log.read_text("utf8", errors="replace")[-2300:])
                    assert any(m == "ReportHeartbeat" for m, _, _ in center.calls)
                finally:
                    if proc.poll() is None:
                        children = psutil.Process(proc.pid).children(recursive=True)
                        proc.terminate()
                        for child in children:
                            try:
                                child.terminate()
                            except psutil.NoSuchProcess:
                                pass
                        psutil.wait_procs(children, timeout=4)
                    proc.wait(timeout=10)
        finally:
            config.write_bytes(data)
            await server.close()
            await agent.close()

    asyncio.run(smoke())
    invoke(args + ["--uninstall"], tmp_path)


def test_publish_failure_rolls_back(tmp_path, monkeypatch):
    from existing import publish

    config = tmp_path / "config-gateway.yaml"
    config.write_bytes(b"other: 1\n")
    stage = tmp_path / "stage"
    source = stage / "gateway/packages/gateway.opa"
    source.mkdir(parents=True)
    (source / "extension.py").write_bytes(b"# opa")
    home = tmp_path / "addon"
    packages = tmp_path / "v2"
    def fail(*args):
        raise OSError("simulated failure")
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="simulated failure"):
        publish(config, home, stage, packages, config.read_bytes(), b"new: 1\n")
    assert config.read_bytes() == b"other: 1\n"
    assert not (packages / "gateway.opa").exists() and not home.exists()
    assert not list(tmp_path.glob(".opa-backup-*"))


def test_running_instance_is_not_touched(tmp_path, native):
    import portalocker
    config, args = native
    prior = config.read_bytes()
    with portalocker.Lock(str(tmp_path / "data/.gateway.lock.lock"), mode="a+"):
        invoke(args, tmp_path, fail=True)
    assert config.read_bytes() == prior
    assert not (tmp_path / "addon").exists()
