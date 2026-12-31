"""Run the shipped entry point against small loopback host doubles, no ZIP build or login."""
from contextlib import ExitStack
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import lifecycle
import launch


def write(path, text):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text, encoding="utf8")


def test_numbered_chrome_requires_verified_unique_bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    app = tmp_path / "Google Chrome 2.app"
    executable = app / "Contents/MacOS/Google Chrome"
    write(executable, "test")
    calls = []

    def verify(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, len(calls) - 1)

    monkeypatch.setattr(subprocess, "run", verify)
    assert lifecycle.browser_options("msedge", tmp_path) == {"channel": "msedge"}
    assert lifecycle.browser_options("chrome", tmp_path) == {"executable_path": str(executable)}
    assert calls[0][:2] == ["/usr/bin/codesign", "--verify"] and calls[0][-1] == str(app)
    with pytest.raises(RuntimeError, match="Cannot verify"):
        lifecycle.browser_options("chrome", tmp_path)
    (tmp_path / "Google Chrome 3.app").mkdir()
    assert lifecycle.browser_options("chrome", tmp_path) == {"channel": "chrome"}
    (tmp_path / "Google Chrome 3.app").rmdir()
    (tmp_path / "Google Chrome.app").mkdir()
    assert lifecycle.browser_options("chrome", tmp_path) == {"channel": "chrome"}
    assert len(calls) == 2


def fixture(home, web=False):
    for name in ("launch.py", "lifecycle.py"):
        shutil.copyfile(ROOT / name, home / name)
    info = dict(local="sample", roles=["gateway", "worker"], web=web)
    for role, host, packages in (
        ("worker", "jiuwenswarm", ("opa_tool",)),
        ("gateway", "agent_gateway", ("opa_service", "opa_gateway_plugins")),
    ):
        info[role + "_python"] = sys.executable
        info[role + "_root"] = str(home / "hosts")
        write(home / "hosts" / host / "__init__.py", "")
        for name in (*packages, "opa_tool_common"):
            write(home / role / "lib" / name / "__init__.py", "")
    write(home / "gateway/lib/opa_service/communication/__init__.py", "")
    app = dict(managed_bindings={"sample": {"agent": "desk"}}, accounts={"sample": True},
               organization="example.test", owner=dict(channels=["web"]),
               send=dict(identities={"sample": "sample"}), collaboration={"profiles": {}})
    settings = dict(extensions={}, gateway=dict(opa_local_integration=app))
    write(home / "gateway/settings.json", json.dumps(settings))
    write(home / "instance.json", json.dumps(info))
    common = """
import os, json, socket, time
from pathlib import Path
def serve(key, message):
    with socket.socket() as s:
        s.bind(("127.0.0.1", int(os.environ[key])))
        s.listen()
        print(message, flush=True)
        time.sleep(40)
"""
    write(home / "hosts/jiuwenswarm/server/app_agentserver.py", common + """
def main():
    assert "OPA_INSTANCE_PASSWORD" not in os.environ
    assert "SECRET_VARIABLE" not in os.environ
    serve("AGENT_SERVER_PORT", "runtime worker agent_ready")
""")
    write(home / "hosts/agent_gateway/app_gateway.py", common + """
def main():
    root = Path(os.environ["AGENT_GATEWAY_CONFIG_DIR"])
    cfg = json.loads((root / "config-gateway.yaml").read_bytes())["gateway"]["opa_local_integration"]
    assert os.environ["OPA_INSTANCE_PASSWORD"] == "fake-secret"
    assert "SECRET_VARIABLE" not in os.environ
    assert os.environ["GATEWAY_WEB_READY_TIMEOUT_SECONDS"] == "300"
    assert cfg["acceptance_ready"]
    if "tui" in cfg["accounts"]:
        assert cfg["owner"]["channels"] == ["web", "tui"]
        assert cfg["send"]["identities"]["tui"] == "sample"
    else:
        assert cfg["owner"]["channels"] == ["web"]
    (root / "opa-ready").write_text("r-" + "a"*32 + "/sample/gateway-sample")
    serve("GATEWAY_PORT", "ready")
""")
    return settings


def test_runtime_owner_and_direct_overrides_are_explicit(tmp_path):
    cfg = fixture(tmp_path)
    app = cfg["gateway"]["opa_local_integration"]
    launch.configure_runtime(cfg, {"password": "stand-in"})
    assert app["owner"]["channels"] == ["web"]
    assert "tui" not in app["accounts"]
    with pytest.raises(ValueError, match="authenticated"):
        launch.configure_runtime(cfg, {"tui_owner": True})
    app["peer_binding"] = "collaboration"
    cfg["extensions"]["peer_bindings"] = {}
    binding = {"owner": "opa", "driver": {"node": "gateway-sample"}}
    launch.configure_runtime(cfg, {"binding": binding, "profiles": {"work": {"enabled": True}}})
    assert cfg["extensions"]["peer_bindings"]["collaboration"] == binding
    assert app["collaboration"]["profiles"]["sample/desk@example.test"]["work"]["enabled"]
    assert "stand-in" not in json.dumps(cfg)


@pytest.mark.skipif(sys.platform != "win32" or sys.version_info[:2] != (3, 12), reason="Windows release")
def test_real_launch_children_and_cleanup(tmp_path, monkeypatch):
    installed = fixture(tmp_path)
    monkeypatch.setenv("SECRET_VARIABLE", "must-not-leak")
    ports = (*lifecycle.available_ports(3), None)
    run = tmp_path / "run"
    routes = {}
    try:
        with ExitStack() as stack:
            children = lifecycle.start_installed(stack, tmp_path, run, ports, password="fake-secret",
                password_env="SECRET_VARIABLE", options={"tui_owner": True}, routes=routes)
            assert routes["sample"].endswith("/sample/gateway-sample")
            status = subprocess.check_output([sys.executable, "-I", "-B", str(tmp_path / "launch.py"), "status"])
            assert json.loads(status)["opa"] == "online"
            assert len(children) == 2
            with pytest.raises(RuntimeError, match="already running"):
                with lifecycle.instance_lock(tmp_path):
                    pass
            assert "fake-secret" not in str(status)
            assert "fake-secret" not in (run / "config/config-gateway.yaml").read_text()
            assert installed == json.loads((tmp_path / "gateway/settings.json").read_bytes())
    except Exception:
        for path in run.glob("*.log"):
            print(path.read_text(errors="replace"))
        raise
    assert lifecycle.status(tmp_path)["state"] == "stopped"
    assert all(p.poll() is not None for _, p in children)
    assert not any(lifecycle.listening(port) for port in ports if port)


def test_partial_failure_stops_only_started_services(tmp_path, monkeypatch):
    fixture(tmp_path)
    stopped = []

    def spawn(stack, cmd, env, log, port, **kw):
        if log.stem == "gateway":
            raise RuntimeError("gateway failed")
        stack.callback(stopped.append, log.stem)
        log.touch()
        return object()

    monkeypatch.setattr(lifecycle, "start_service", spawn)
    monkeypatch.setattr(lifecycle, "wait_until", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="gateway failed"), ExitStack() as stack:
        lifecycle.start_installed(stack, tmp_path, tmp_path / "run",
                                  (*lifecycle.available_ports(3), None), password="stand-in")
    assert stopped == ["agentserver"]
    assert lifecycle.status(tmp_path)["state"] == "stopped"


def test_web_waits_for_user_and_removes_only_current_token(tmp_path, monkeypatch):
    fixture(tmp_path, web=True)
    run = tmp_path / "run"
    order = []

    class Child:
        pid = 100
        def poll(self):
            return None

    def spawn(stack, cmd, env, log, port, **kw):
        log.touch()
        order.append(log.stem)
        if log.stem == "gateway":
            assert kw["request"]["local_web"] and not kw["request"]["password"]
            write(run / "web-owner.token", "stand-in")
        return Child()

    monkeypatch.setattr(lifecycle, "start_service", spawn)
    monkeypatch.setattr(lifecycle, "wait_until", lambda *a, **k: order.append(a[1]))
    with ExitStack() as stack:
        lifecycle.start_installed(stack, tmp_path, run, lifecycle.available_ports(4))
        assert lifecycle.status(tmp_path)["opa"] == "awaiting_login"
        assert order == ["agentserver", "WorkSwarm worker", "gateway", "web"]
    assert not (run / "web-owner.token").exists()


@pytest.mark.skipif(sys.platform != "win32" or sys.version_info[:2] != (3, 12), reason="Windows release")
def test_start_status_stop_cli(tmp_path):
    fixture(tmp_path)
    ports = lifecycle.available_ports(3)
    cmd = [sys.executable, "-I", "-B", str(tmp_path / "launch.py")]
    proc = subprocess.Popen([*cmd, "start", "--password-stdin", "--agent-port", str(ports[0]),
                             "--backend-port", str(ports[1]), "--tui-port", str(ports[2])],
                            stdin=subprocess.PIPE, start_new_session=sys.platform != "win32")
    try:
        with proc.stdin:
            proc.stdin.write(b"fake-secret\n")
        lifecycle.wait_until(proc, "managed start", lambda: lifecycle.status(tmp_path)["state"] == "ready", 20)
        state = json.loads(subprocess.check_output([*cmd, "status", "--json"]))
        assert state["ports"]["tui"] == ports[2]
        subprocess.run([*cmd, "stop"], timeout=35, check=True)
        assert proc.wait(timeout=5) == 0
    finally:
        lifecycle.stop_manual(proc)
    assert lifecycle.status(tmp_path)["state"] == "stopped"
    assert not any(lifecycle.listening(port) for port in ports)


@pytest.mark.parametrize("fixed", [True, False])
def test_installed_personal_web_contract(tmp_path, monkeypatch, fixed):
    from types import SimpleNamespace
    import install
    bundle = tmp_path / "bundle"
    monkeypatch.setattr(install, "ROOT", bundle)
    write(bundle / "config/relay.json", json.dumps(dict(
        organization="example.org", organization_center_url="https://example.org/opa/v1/center",
        relay_url="wss://example.org/opa/v1/relay")))
    write(bundle / "web/extension.py", "personal web")
    write(bundle / "gateway/applications/opa/extension.py", "standard")
    (bundle / "gateway/applications/opa_protocol").mkdir()
    policies = tmp_path / "accounts.json"
    write(policies, "{}")
    args = SimpleNamespace(profile="relay", account="alice" if fixed else None,
                           agent="desk" if fixed else None, binding=None, web=True,
                           profiles=None, opa_accounts=policies)
    home, info = tmp_path / "new", dict(personal_web=True)
    install.gateway(args, home, info)
    cfg = launch.settings(home / "gateway", home / "cfg")
    app = cfg["gateway"]["opa_local_integration"]
    assert app["personal_web"] and "contract_version" not in app
    assert app["account_file"] == str(policies.resolve())
    assert "workspace_setup" not in app
    assert "password" not in str(app) and not app["replace_binding"]
    assert app.get("web_account_login", False) is (not fixed)
    if fixed:
        assert app["owner"]["identity_mapping"] == {"alice": "alice"}
    else:
        assert app["managed_bindings"] == app["accounts"] == {}
        assert app["owner"]["local_user"] == "local-web"
    assert (home / "gateway/applications/opa/extension.py").read_text() == "personal web"
    assert not (home / "gateway/applications/opa_protocol").exists()


def test_workspace_setup_uses_final_instance_paths(tmp_path):
    source = tmp_path / "stage/gateway"
    root = tmp_path / "installed/gateway"
    app = dict(personal_web=True, web_account_login=True, send={})
    def render():
        write(source / "settings.json", json.dumps(dict(
            gateway=dict(opa_local_integration=app), extensions={})))
        return launch.settings(source, tmp_path / "cfg", installed=root)["gateway"]["opa_local_integration"]
    assert render()["workspace_setup"] == dict(
        examples=str(root / "resources/examples"), folders=str(root.parent / "personal-folders"))
    app["web_account_login"] = False
    assert "workspace_setup" not in render()
    app.update(web_account_login=True, personal_web=False)
    assert "workspace_setup" not in render()
    app.update(personal_web=True, workspace_setup={"folders": "custom", "examples": "templates"})
    assert render()["workspace_setup"] == app["workspace_setup"]


def test_catalog_preserves_existing_and_publishes_before_registering(tmp_path):
    source = tmp_path / "src/workswarm-builtin"
    skills = tmp_path / "data/skills"
    skills.mkdir(parents=True)
    write(source / "SKILL.md", "catalog")
    write(lifecycle.extended_path(source) / "references" / ("a" * 70) / ("b" * 70) / "example.md", "body")
    existing = skills / "opa-tool/SKILL.md"
    write(existing, "user")
    calls = []

    def register(folder, names):
        assert (folder / names[0] / "SKILL.md").read_text() == "catalog"
        calls.append(names)
        write(folder / "skills_state.json", json.dumps({"installed_plugins": [
            {"name": names[0], "source": "builtin"}]}))

    lifecycle.install_catalog(source, skills, register)
    write(skills / source.name / "SKILL.md", "changed locally")
    lifecycle.install_catalog(source, skills, register)
    assert calls == [["workswarm-builtin"]]
    assert (skills / source.name / "SKILL.md").read_text() == "changed locally"
    assert existing.read_text() == "user"


def test_worker_wait_handles_fragmented_lines_and_requires_agent_ready(tmp_path, monkeypatch):
    log = tmp_path / "agentserver.log"
    log.write_bytes(b"runtime worker ipc ready\nruntime worker agent_")

    def wait(proc, name, ready, timeout):
        assert timeout == 360
        assert not ready()
        with log.open("ab") as out:
            out.write(b"ready pid=42\n")
        assert ready()

    monkeypatch.setattr(lifecycle, "wait_until", wait)
    lifecycle.wait_for_worker(None, log)


def test_worker_timeout_reports_last_phase(tmp_path, monkeypatch):
    log = tmp_path / "agentserver.log"
    log.write_bytes(b"runtime worker ipc ready\n")

    def timeout(*args, **kw):
        assert not args[2]()
        raise TimeoutError

    monkeypatch.setattr(lifecycle, "wait_until", timeout)
    with pytest.raises(TimeoutError, match="IPC connected.*agentserver.log"):
        lifecycle.wait_for_worker(None, log)


def test_managed_model_connections_are_scoped_to_request(tmp_path):
    path = tmp_path / "config.yaml"
    config = b"""models:
  defaults:
    - model_id: mdl_default_primary
      model_client_config:
        api_base: ${API_BASE}
        api_key: ${API_KEY}
        # user comment
"""
    path.write_bytes(config)
    lifecycle.isolate_model_connections(path)
    lifecycle.isolate_model_connections(path)
    assert path.read_bytes() == config.replace(b"        api_base:", b"        use_shared_llm_http_client: false\n        api_base:")
    explicit = path.read_bytes().replace(b"false", b"true")
    path.write_bytes(explicit)
    lifecycle.isolate_model_connections(path)
    assert path.read_bytes() == explicit


@pytest.mark.parametrize("setting", [None, True, False])
def test_personal_profile_preserves_model_isolation_after_yaml_roundtrip(tmp_path, setting):
    import yaml
    client = dict(api_base="${API_BASE}", api_key="${API_KEY}")
    if setting is not None:
        client["use_shared_llm_http_client"] = setting
    config = dict(permissions=dict(tools={}), models=dict(defaults=[
        dict(model_id="mdl_default_primary", model_client_config=client)]))
    lifecycle.personal_settings(config)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    lifecycle.isolate_model_connections(path)
    assert client["use_shared_llm_http_client"] is (False if setting is None else setting)
    assert yaml.safe_load(path.read_bytes()) == config

def test_worker_local_app_data_is_private(tmp_path):
    original = {"LOCALAPPDATA": "shared"}
    env = lifecycle.worker_environment(tmp_path, original)
    assert original == {"LOCALAPPDATA": "shared"}
    if sys.platform == "win32":
        local = tmp_path / "worker/local-app-data"
        assert Path(env["LOCALAPPDATA"]) == local.resolve()
        assert local.is_dir()
        assert lifecycle.worker_environment(tmp_path, original) == env
    else:
        assert env == original


def test_browser_temp_is_local_and_restored(tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("TEMP", "original")
    monkeypatch.delenv("TMPDIR", raising=False)
    old_tmp = os.environ.get("TMP")
    with pytest.raises(RuntimeError):
        with lifecycle.browser_temp(tmp_path):
            root = Path(os.environ["TEMP"])
            assert root.parent == tmp_path.resolve() and root.is_dir()
            assert os.environ["TMP"] == os.environ["TMPDIR"] == str(root)
            raise RuntimeError("browser failed")
    assert not root.exists()
    assert os.environ["TEMP"] == "original"
    assert os.environ.get("TMP") == old_tmp
    assert "TMPDIR" not in os.environ
