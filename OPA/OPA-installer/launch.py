"""Per-instance entry point. All host and plugin paths are resolved here."""
import argparse
import asyncio
from contextlib import ExitStack
from getpass import getpass
from uuid import uuid4
from hashlib import sha256
import importlib.metadata as metadata
import json
import logging
import os
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import sys
import tempfile

HOME = Path(__file__).resolve().parent
GW = HOME / "gateway"
WORK = HOME / "worker"


def settings(source, dest, ui=None, *, installed=None, runtime=None):
    cfg = json.loads((source / "settings.json").read_bytes())
    root = installed or source
    ext = cfg["extensions"]
    paths = [str(root / "applications")]
    if ui:
        paths.append(str(ui))
    ext.update(extension_dirs=";".join(paths), install_dir=str(root / "packages"))
    app = cfg["gateway"]["opa_local_integration"]
    if (app.get("personal_web") and app.get("web_account_login")
            and not app.get("account_file") and "workspace_setup" not in app):
        app["workspace_setup"] = {
            "examples": str(root / "resources" / "examples"),
            "folders": str(root.parent / "personal-folders"),
        }
    ca = str(root / "resources/trust/opa-ioa-ca.crt")
    app["organization_center_ca_file"] = ca
    if "relay_url" in app["send"]:
        app["send"]["relay_ca_file"] = ca
    if runtime:
        configure_runtime(cfg, runtime)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "config-gateway.yaml").write_text(json.dumps(cfg, indent=2), encoding="utf8")
    return cfg


def environment(role, info, args):
    frontend = args.action == "frontend"
    root = HOME / ("frontend" if frontend else role)
    data = root / "data"
    for name in ("AGENT_GATEWAY_HOME", "AGENT_GATEWAY_DATA_DIR", "AGENT_GATEWAY_CONFIG_DIR",
                 "JIUWENSWARM_GATEWAY_CONFIG_DIR", "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN"):
        os.environ.pop(name, None)
    if frontend:
        for key in list(os.environ):
            if key == "OPA_WORKSPACE_HOME" or key.startswith(("OPA_CALENDAR_", "OPA_AGENDA_", "OPA_BINDING_")):
                os.environ.pop(key)
        os.environ["AGENT_GATEWAY_HOME"] = str(root)
    for key in list(os.environ):
        if key.startswith("OPA_LOCAL_") or key in ("OPA_INSTANCE_PASSWORD", "JIUWENSWARM_FRONT_EXTENSION"):
            os.environ.pop(key, None)
    os.environ.update(JIUWENSWARM_CONFIG_URL="off", AGENT_SERVER_HOST="127.0.0.1",
                      AGENT_SERVER_PORT=str(args.agent_port), EXTENSION_DATA_DIR=str(data / "extension"),
                      EXTENSION_INSTALL_DIR=str(data / "extension_pkgs"),
                      EXTENSION_STORE_DIR=str(data / "extension/store"),
                      EXTENSION_STATE_DIR=str(data / "extension/state"))
    if role == "worker":
        os.environ.update(JIUWENSWARM_HOME=str(root), JIUWENSWARM_DATA_DIR=str(data),
                          JIUWENSWARM_DATA_LAYOUT="legacy")
        return
    for name in ("JIUWENSWARM_HOME", "JIUWENSWARM_DATA_DIR"):
        os.environ.pop(name, None)
    os.environ.update(AGENT_GATEWAY_HOME=str(GW), AGENT_GATEWAY_CONFIG_DIR=str(GW / "config"),
                      AGENT_GATEWAY_DATA_DIR=str(data), GATEWAY_HOST="127.0.0.1",
                      GATEWAY_PORT=str(args.tui_port), WEB_PORT=str(args.backend_port),
                      EXTENSION_INSTALL_DIR=str(GW / "packages"), OPA_JIUWENSWARM_VERSION="0.2.11",
                      OPA_LOCAL_ACCOUNT=info["local"], OPA_LOCAL_ORIGIN=f"http://127.0.0.1:{args.web_port}")


def paths(role, info):
    sys.path.insert(0, str(HOME))
    from lifecycle import check_platform
    check_platform(info.get("platform", "win_amd64"))
    root = HOME / role
    lib = root / "lib"
    vendor = root / "vendor"
    # Host packages win over fallback dependencies. OPA itself is always instance-local.
    modules = ("opa_tool_common", "opa_tool", "opa_gateway_plugins", "opa_service")
    sys.path[:] = [p for p in sys.path if not any((Path(p) / m / "__init__.py").is_file()
                                                 for m in modules) or Path(p).name == "site-packages"]
    roots = [info[role + "_root"], str(lib)]
    if role == "worker" and info.get("worker_gateway_root"):
        sys.path.insert(0, str(HOME))
        from lifecycle import worker_gateway
        roots.insert(0, worker_gateway(info["worker_gateway_root"], info["worker_dependency"]))
    sys.path[:0] = roots
    sys.path.append(str(vendor))
    os.environ["PYTHONPATH"] = os.pathsep.join([*roots, str(vendor)])
    from packaging.requirements import Requirement
    for dist in metadata.distributions(path=[str(lib)]):
        for value in dist.requires or ():
            req = Requirement(value)
            if req.marker and not req.marker.evaluate():
                continue
            actual = metadata.version(req.name)
            if actual not in req.specifier:
                raise RuntimeError(f"Host conflict: {req}, found {actual}")
    import opa_tool_common
    if not Path(opa_tool_common.__file__).is_relative_to(lib):
        raise RuntimeError("Shadowed OPA installation")
    if role == "gateway":
        if info.get("personal_web"):
            from opa_gateway_plugins.workspace.runner import run
            if run("function invoke(x){return x}", {"ready": True}) != {"ready": True}:
                raise RuntimeError("Cannot execute workspace JavaScript")
        import agent_gateway as host
        import opa_service, opa_gateway_plugins
        from opa_service import communication
        for mod in (opa_service, communication, opa_gateway_plugins):
            if not Path(mod.__file__).is_relative_to(lib):
                raise RuntimeError(f"Shadowed module {mod.__name__}")
    else:
        import opa_tool
        if not Path(opa_tool.__file__).is_relative_to(lib):
            raise RuntimeError("Shadowed Worker installation")
        import jiuwenswarm as host
    if not Path(host.__file__).resolve().is_relative_to(Path(info[role + "_root"])):
        raise RuntimeError("Wrong host import")


def worker(info, register):
    from jiuwenswarm.server.runtime import extension_package_manager as packages

    if info["web"] and not (Path(info["worker_root"]) / "jiuwenswarm/channels/web/frontend/dist/index.html").is_file():
        raise RuntimeError("Missing native Jiuwenswarm frontend dist")
    if info["web"]:
        from playwright.sync_api import sync_playwright
    if info.get("personal_web"):
        import jiuwenswarm.enterprise.capabilities.experts.request_packages
    if not register:
        return
    agent = WORK / "data/profile/agent"
    agent.mkdir(parents=True)
    local = packages.get_local_root("plugin_packages")
    if not local.resolve().is_relative_to(WORK):
        raise RuntimeError("Worker profile escaped the instance")
    if info.get("personal_web"):
        import yaml
        import lifecycle
        from opa_tool.install_owner import install_collaboration
        config = WORK / "data/config/config.yaml"
        data = yaml.safe_load(config.read_text("utf8"))
        lifecycle.personal_settings(data)
        config.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf8")
        install_collaboration()
    for src in (() if info.get("personal_web") else sorted((WORK / "plugins").iterdir())):
        # Validate the signed declarations against the installed SDK before
        # registering them. Registration alone does not load the tool classes.
        definitions = runpy.run_path(str(src / "owner.py"))
        manifest = json.loads((src / "manifest.json").read_bytes())
        for tool in manifest["tools"]:
            definitions[tool["class"]]()
        shutil.copytree(src, local / src.name)
        packages.install_plugin_package({"id": src.name})
        print("Registered", src.name)
    library = agent / "workspace/skills"
    for src in (WORK / "skills").iterdir():
        shutil.copytree(src, library / src.name)
        print("Installed skill", src.name)


async def probe(cfg):
    from agent_gateway.extensions.manager import ExtensionManager
    from agent_gateway.extensions.registry import ExtensionRegistry
    from agent_gateway.extensions_v2.loader import load_gateway_packages, release_package_modules

    registry = ExtensionRegistry(None, cfg, logging.getLogger("opa"), callback_framework_factory=lambda: None)
    manager = ExtensionManager(registry)
    packages = []
    try:
        await manager.load_all_extensions()
        app = registry.get_application_plugin("opa")
        if not app or registry.get_agent_server_client_extension() is not app:
            raise RuntimeError("OPA client registration failed")
        await app.initialize(cfg)
        packages = load_gateway_packages(GW / "packages")
        if not any(p.package_id == "gateway.opa" and len(p.handlers) == 3 for p in packages):
            raise RuntimeError("Missing V2 events")
        print("Gateway application, client, transport configuration and V2 events OK")
    finally:
        for package in packages:
            release_package_modules(package)
        await manager.shutdown_all_extensions()
        await registry.aclose()


def web_assets(info, runtime):
    frame = secrets.token_urlsafe(32)
    ui = runtime / "ui"
    shutil.copytree(GW / "web/opa_ui", ui / "opa_ui")
    index = ui / "opa_ui/frontend/dist/index.html"
    index.write_text(index.read_text("utf8").replace("__OPA_FRAME_KEY__", frame), "utf8")
    dist = runtime / "dist"
    shutil.copytree(Path(info["worker_root"]) / "jiuwenswarm/channels/web/frontend/dist", dist)
    shutil.copyfile(GW / "web/owner-bridge.js", dist / "opa-owner-bridge.js")
    index = dist / "index.html"
    html = index.read_text("utf8")
    if "</head>" not in html:
        raise ValueError("Unsupported Web dist")
    script = f'<script defer data-frame-hash="{sha256(frame.encode()).hexdigest()}" src="/opa-owner-bridge.js"></script>'
    if info.get("personal_web"):
        shutil.copyfile(GW / "web/owner_panel.js", dist / "opa-owner-panel.js")
        script += '<script defer data-personal src="/opa-owner-panel.js"></script>'
    index.write_text(html.replace("</head>", script + "</head>", 1), "utf8")
    return ui, dist


def configure_runtime(cfg, request):
    """Apply transient options only to the current invocation, never to installed settings."""
    app = cfg["gateway"]["opa_local_integration"]
    bindings = app["managed_bindings"]
    if request.get("password"):
        if not bindings:
            raise ValueError("Dynamic login requires Web authentication")
        app["acceptance_ready"] = True
    if request.get("tui_owner"):
        if len(bindings) != 1 or not request.get("password"):
            raise ValueError("TUI requires one fixed, authenticated account")
        account, = bindings
        app["owner"]["channels"] = ["web", "tui"]
        app["accounts"]["tui"] = secrets.token_hex(24)
        app["send"]["identities"]["tui"] = account
    if "profiles" in request:
        account, = bindings
        agent = f"{account}/{bindings[account]['agent']}@{app['organization']}"
        app["collaboration"]["profiles"] = {agent: request["profiles"]}
    if request.get("binding"):
        binding = request["binding"]
        account, = bindings
        if binding["owner"] != "opa" or binding["driver"]["node"] != "gateway-" + account:
            raise ValueError("Direct binding owner or node mismatch")
        cfg["extensions"]["peer_bindings"][app["peer_binding"]] = binding
        app["collaboration"]["wait_seconds"] = 16


def managed_gateway(info):
    request = json.load(sys.stdin.buffer)
    run = Path(request["run"])
    ui = None
    if request["local_web"]:
        if not info["web"]:
            raise ValueError("Install with --web before enabling local login")
        ui, _ = web_assets(info, run)
        token = secrets.token_urlsafe(32)
        with (run / "web-owner.token").open("x", encoding="ascii") as file:
            file.write(token)
        os.environ["OPA_LOCAL_DIGEST"] = sha256(token.encode()).hexdigest()
    if request["password"]:
        os.environ["OPA_INSTANCE_PASSWORD"] = request["password"]
    elif request["local_web"]:
        os.environ["OPA_LOCAL_WEB_LOGIN"] = "1"
    else:
        raise ValueError("Missing authentication")
    settings(GW, run / "config", ui, runtime=request)
    os.environ["AGENT_GATEWAY_CONFIG_DIR"] = str(run / "config")
    from agent_gateway.app_gateway import main
    main()


def supervise_instance(info, args):
    # -I omits the script directory. Only load the installed supervisor.
    sys.path.insert(0, str(HOME))
    import lifecycle
    if args.action == "status":
        print(json.dumps(lifecycle.status(HOME)))
        return
    if args.action == "stop":
        return lifecycle.request_stop(HOME)
    if args.open_web and not info["web"]:
        raise ValueError("--open-web requires an installation with --web")
    password = None
    if not info["web"]:
        if args.password_stdin and sys.stdin.isatty():
            raise ValueError("--password-stdin requires a pipe")
        password = sys.stdin.readline().rstrip("\r\n") if args.password_stdin else getpass("Center password: ")
    elif args.password_stdin:
        raise ValueError("Web installations use the login form")
    run = HOME / "runs" / uuid4().hex[:12]
    ports = args.agent_port, args.backend_port, args.tui_port, args.web_port if info["web"] else None
    try:
        with ExitStack() as stack:
            children = lifecycle.start_installed(stack, HOME, run, ports, password=password)
            print(json.dumps(lifecycle.status(HOME)), flush=True)
            browser = None
            if args.open_web:
                browser = subprocess.Popen([info["worker_python"], "-I", "-B", str(HOME / "launch.py"),
                                            "browser", "--web-port", str(args.web_port), "--run", str(run)],
                                           env=lifecycle.clean_environment(None))
                stack.callback(lifecycle.stop, browser)
            lifecycle.supervise(children, browser=browser, run=run)
    except KeyboardInterrupt:
        print("Stopped.")


def serve(info, args):
    os.environ["JIUWENSWARM_GATEWAY_INTERNAL_TOKEN"] = secrets.token_hex(32)
    sys.argv = ["agent-gateway", "--port", str(args.backend_port)]
    if args.managed:
        return managed_gateway(info)
    if not info["web"]:
        password = getpass("Center password: ")
        if not password:
            raise ValueError("Password required")
        os.environ["OPA_INSTANCE_PASSWORD"] = password
        from agent_gateway.app_gateway import main
        return main()
    with tempfile.TemporaryDirectory(dir=GW) as temp:
        runtime = Path(temp)
        ui, dist = web_assets(info, runtime)
        settings(GW, runtime / "config", ui)
        token = secrets.token_urlsafe(32)
        os.environ.update(AGENT_GATEWAY_CONFIG_DIR=str(runtime / "config"),
                          OPA_LOCAL_DIGEST=sha256(token.encode()).hexdigest(), OPA_LOCAL_WEB_LOGIN="1")
        web = subprocess.Popen([info["worker_python"], "-I", "-B", str(HOME / "launch.py"),
                                "frontend", "--dist", str(dist), "--web-port", str(args.web_port),
                                "--backend-port", str(args.backend_port)])
        try:
            with (GW / "web-owner.token").open("x", encoding="ascii") as file:
                file.write(token)
            try:
                from agent_gateway.app_gateway import main
                main()
            finally:
                (GW / "web-owner.token").unlink(missing_ok=True)
        finally:
            web.terminate()
            web.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "status", "stop", "worker", "gateway", "frontend", "browser", "configure",
                                           "check-worker", "check-gateway", "register-worker"])
    parser.add_argument("--agent-port", type=int, default=18881)
    parser.add_argument("--backend-port", type=int, default=18882)
    parser.add_argument("--tui-port", type=int, default=18883)
    parser.add_argument("--web-port", type=int, default=18884)
    parser.add_argument("--dist")
    parser.add_argument("--open-web", action="store_true")
    parser.add_argument("--json", action="store_true", help="status always returns JSON")
    parser.add_argument("--password-stdin", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--run", type=Path, help="Managed run directory for browser authorization")
    parser.add_argument("--check", action="store_true", help="Check the login form headlessly (browser only)")
    args = parser.parse_args()
    os.chdir(HOME)
    info = json.loads((HOME / "instance.json").read_bytes())
    action = args.action
    role = "worker" if action in ("worker", "frontend", "check-worker", "register-worker") else "gateway"
    if role not in info["roles"]:
        parser.error(f"{role} not installed")
    if action in ("start", "status", "stop"):
        if Path(sys.executable).absolute() != Path(info["gateway_python"]).absolute():
            parser.error("Use the installed Gateway interpreter")
        return supervise_instance(info, args)
    if action == "browser":
        for key in list(os.environ):
            if key == "OPA_WORKSPACE_HOME" or key.startswith(("OPA_CALENDAR_", "OPA_AGENDA_", "OPA_BINDING_")):
                os.environ.pop(key)
        if not info["web"]:
            parser.error("Install with --web first")
        sys.path.insert(0, str(HOME))
        from lifecycle import open_owner
        return open_owner(args.web_port, args.run or GW, check=args.check)
    if Path(sys.executable).absolute() != Path(info[role + "_python"]):
        raise RuntimeError(f"Use {info[role + '_python']}")
    environment(role, info, args)
    paths(role, info)
    if info.get("personal_web") and role == "worker" and action != "frontend":
        from importlib.resources import files
        sys.path.insert(0, str(HOME))
        os.environ["EXTENSION_DIRS"] = str(files("opa_tool.jiuwenswarm").joinpath("agent_extensions"))
    if action in ("check-worker", "register-worker"):
        worker(info, action == "register-worker")
    elif action in ("configure", "check-gateway"):
        cfg = settings(GW, GW / "config")
        if action == "check-gateway":
            if info["web"]:
                # Gateway loads these handlers lazily when it creates the Web channel.
                import agent_gateway.channel_manager.web.extension_package_handlers
            import quickjs
            quickjs.Context()
            asyncio.run(probe(cfg))
    elif action == "worker":
        from jiuwenswarm.server.app_agentserver import main as start
        sys.argv = ["jiuwenswarm-agentserver", "--port", str(args.agent_port)]
        start()
    elif action == "frontend":
        from jiuwenswarm.channels.web.app_web import main as start
        sys.argv = ["jiuwenswarm-web", "--host", "127.0.0.1", "--port", str(args.web_port),
                    "--dist", args.dist, "--proxy-target", f"http://127.0.0.1:{args.backend_port}",
                    "--log-level", "WARNING"]
        start()
    else:
        serve(info, args)


if __name__ == "__main__":
    main()
