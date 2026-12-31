"""Single-instance adapters for native checkouts, manual profiles and installed releases."""
from hashlib import sha256
from importlib.util import find_spec
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from uuid import uuid4

import host_environment as hosts
from worker_components import (check_personal_worker, extension_environment, install,
                               personal_worker_path, swarm_environment, worker_package)
import lifecycle
from lifecycle import worker_ready


def identities(gateway_user, swarm_user):
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", gateway_user):
        raise ValueError("Gateway username must be a lowercase organization account")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", swarm_user):
        raise ValueError("WorkSwarm username must be a single profile name")
    return {"node": f"gateway-{gateway_user}", "local_accounts": [gateway_user],
            "identities": {"tui": gateway_user}}


def tui_command():
    configured_root = os.environ.get("OPA_WORKSWARM_ROOT")
    package = find_spec("jiuwenswarm")
    root = Path(configured_root) / "jiuwenswarm" if configured_root else Path(package.origin).parent if package else None
    node = shutil.which("node")
    if node and root:
        entry = root / "channels" / "tui" / "frontend" / "dist" / "index.js"
        if entry.is_file():
            return [node, str(entry.resolve())]
    executable = shutil.which("jiuwenswarm-tui")
    if executable:
        return [executable]
    raise RuntimeError("Build the WorkSwarm TUI with the host setup script and install Node.js")


def check_relay_gateway(package):
    if not (package / "extensions_v2/assembly.py").is_file():
        raise RuntimeError("Relay requires the native Gateway extensions_v2 SDK. Check OPA_GATEWAY_ROOT.")


def gateway_package():
    return hosts.GATEWAY_ROOT / "agent_gateway"


def service_executables():
    executables = tuple(hosts.workswarm_executable(name) for name in ("agentserver", "gateway"))
    if not all(path.is_file() for path in executables):
        raise RuntimeError("Run the host setup script before starting this host")
    hosts.check_gateway_sources()
    check_relay_gateway(gateway_package())
    return executables


def native_source(path=None):
    root = Path(path or os.environ.get("OPA_WORKSWARM_ROOT", hosts.NATIVE_ROOT)).resolve()
    if not (root / "jiuwenswarm/runtime/client_tools.py").is_file():
        raise ValueError("Set --native-root or OPA_WORKSWARM_ROOT to native Jiuwenswarm with ClientTool support")
    if hosts.PROFILE:
        if root != hosts.PROFILE.swarm:
            raise ValueError("Use the Worker from the ZIP installation")
    else:
        hosts.host_versions.check_pair(hosts.GATEWAY_ROOT, root)
    return root


def web_dist(native_root):
    return native_root / "jiuwenswarm/channels/web/frontend/dist"


WEB_DEFAULTS = (5173, 5174)


def frontend_ports(tui_ports, requested):
    reserved = [*tui_ports, *(p for p in requested if p is not None)]
    if len(set(reserved)) != len(reserved) or any(not 1 <= p <= 65535 for p in reserved):
        raise ValueError("TUI and Web ports must be distinct and in 1..65535")
    hosts.available_ports(0, reserved=reserved)
    ports = list(requested)
    for i, default in enumerate(WEB_DEFAULTS[:len(requested)]):
        if ports[i] is None and default not in reserved:
            try:
                hosts.available_ports(0, reserved=(default,))
            except RuntimeError:
                continue
            ports[i] = default
            reserved.append(default)
    free = iter(hosts.available_ports(ports.count(None), reserved=reserved))
    return tuple(p if p is not None else next(free) for p in ports)


def prepare_web(native_root, tui_ports, requested):
    dist = web_dist(native_root)
    if not hosts.workswarm_executable("web").is_file() or not (dist / "index.html").is_file():
        raise RuntimeError(f"Web requires jiuwenswarm-web and {dist / 'index.html'}. "
                           "Run setup and build the Web frontend or use -NoWeb / --no-web.")
    return frontend_ports(tui_ports, requested)


def stage_owner_page(destination, frame_key=None, *, installed=None):
    """The Gateway serves the application in the native navigation iframe."""
    manifest = assets = hosts.PLUGIN_SOURCE / "owner_ui"
    if installed is not None and (installed / "opa-web/extension.yaml").is_file():
        manifest = installed / "opa-web"
        assets = manifest / "frontend/dist"
    dist = destination / "frontend/dist"
    dist.mkdir(parents=True)
    shutil.copyfile(manifest / "extension.yaml", destination / "extension.yaml")
    for name in ("index.html", "session.css", "session.js"):
        shutil.copyfile(assets / name, dist / name)
    if frame_key:
        index = dist / "index.html"
        index.write_text(index.read_text(encoding="utf8").replace("__OPA_FRAME_KEY__", frame_key), encoding="utf8")


def stage_owner_bridge(native_root, run, frame_key, *, personal_web=False):
    """Pair a sandboxed OPA application with its authorized top-level Web window."""
    dist = shutil.copytree(web_dist(native_root), run / "web-dist")
    source = hosts.PLUGIN_SOURCE / "owner_ui/owner-bridge.js"
    shutil.copyfile(source, dist / "opa-owner-bridge.js")
    index = dist / "index.html"
    digest = sha256(frame_key.encode("ascii")).hexdigest()
    script = f'<script defer data-frame-hash="{digest}" src="/opa-owner-bridge.js"></script>'
    if personal_web:
        shutil.copyfile(hosts.PLUGIN_SOURCE / "owner_panel.js", dist / "opa-owner-panel.js")
        script += '<script defer data-personal src="/opa-owner-panel.js"></script>'
    index.write_text(index.read_text(encoding="utf8").replace("</head>", script + "</head>", 1), encoding="utf8")
    return dist


def remove_calendar_settings(env):
    for key in ("OPA_WORKSPACE_HOME", "OPA_CALENDAR_PROVIDER", "OPA_CALENDAR_BINDINGS", "OPA_CALENDAR_MOCK_ROOT",
                "OPA_AGENDA_ROOT", "OPA_AGENDA_SCRIPT"):
        env.pop(key, None)


def start_frontend(stack, native_root, registry, run, port, backend, *, dist=None):
    env = dict(os.environ, PYTHONPATH=str(native_root), JIUWENSWARM_CONFIG_URL="off",
               JIUWENSWARM_HOME=str(run / "web"), JIUWENSWARM_DATA_DIR=str(run / "web/data"),
               AGENT_GATEWAY_HOME=str(run / "web"))
    for key in (registry.get("password_env", "OPA_TEST_ACCOUNTS_PASSWORD"), "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN",
                "JIUWENSWARM_FRONT_EXTENSION", "OPA_INSTANCE_PASSWORD"):
        env.pop(key, None)
    remove_calendar_settings(env)
    for key in ("OPA_BINDING_KEY", "OPA_BINDING_DIR", "OPA_BINDING_MODE"):
        env.pop(key, None)
    command = [str(hosts.workswarm_executable("web")), "--host", "127.0.0.1", "--port", str(port),
               "--dist", str(dist or web_dist(native_root)), "--proxy-target", f"http://127.0.0.1:{backend}"]
    if registry.get("local_web_owner"):
        # The native INFO diagnostics include WebSocket request and response bodies.
        command.extend(["--log-level", "WARNING"])
    return lifecycle.start_service(stack, command, env, run / "web.log", port)


def collaboration_agent(registry, account):
    name = registry.get("agents", {}).get(account)
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Set agents.{account} to the verified organization Agent name")
    return f"{account}/{name}@{registry['organization']}"


def check_collaboration(registry, account, enabled):
    if not enabled:
        raise ValueError("Native Gateway requires collaboration mode")
    if enabled:
        if registry.get("registry_protocol") != "jsonrpc" or registry.get("replace_binding"):
            raise ValueError("Collaboration requires registry_protocol=jsonrpc and forbids replacing bindings")
        if not registry.get("web_account_login"):
            collaboration_agent(registry, account)


def configure_collaboration(config, run, registry, account, *, installed=None):
    direct = registry.get("direct_bindings")
    if installed is None:
        if hosts.PROFILE:
            root = hosts.PROFILE.stage(run / "opa-extensions", direct=bool(direct))
        else:
            from install_gateway_extensions import stage
            root = stage(hosts.GATEWAY_ROOT, run / "opa-extensions", **({"with_peer": True} if direct else {}))
    else:
        root = installed / "opa-extensions"
        if not (root / "applications/opa/extension.yaml").is_file():
            raise ValueError("Install the Gateway extension first: scripts/manual_install.py gateway")
    applications = root / "applications"
    if installed is not None:
        # Keep local browser authentication scoped to this launch, including older profiles.
        app = applications / "opa/extension.py"
        plugin = hosts.PLUGIN_SOURCE / "web_owner_extension.py"
        login = registry.get("web_login") is True
        if login or (app.is_file() and app.read_bytes() == plugin.read_bytes()):
            applications = shutil.copytree(applications, run / "manual-applications")
            original = hosts.PLUGIN_SOURCE / "gateway_app/extension.py"
            shutil.copyfile(plugin if login else original, applications / "opa/extension.py")
    config["extensions"] = dict(extension_dirs=str(applications), install_dir=str(root / "packages"),
                                gateway={"enabled": True})
    config["gateway"]["agent_client"] = {"type": "opa"}
    opa = config["gateway"]["opa_local_integration"]
    if registry.get("personal_web"):
        if direct or not registry.get("web_login") or installed is None:
            raise ValueError("Unified personal login requires an installed local Web profile and Relay")
        opa.update(personal_web=True, organization=registry["organization"])
        if registry.get("account_file"):
            opa["account_file"] = registry["account_file"]
        elif registry.get("workspace_setup") and registry.get("web_account_login"):
            opa["workspace_setup"] = registry["workspace_setup"]
    if registry.get("web_account_login"):
        # Only the browser principal exists until the owner authenticates with Center.
        opa.update(adapter="extensions_v2", mode="collaboration", web_account_login=True,
                   organization=registry["organization"], managed_bindings={}, accounts={},
                   send={k: opa["send"][k] for k in ("relay_url", "relay_ca_file")},
                   owner=dict(enabled=True, mode="authenticated", channels=["web"], local_user=account))
        return
    opa["managed_bindings"][account]["agent"] = registry["agents"][account]
    agent = collaboration_agent(registry, account)
    profiles = registry.get("profiles", {}).get(agent, {})
    opa.update(adapter="extensions_v2", mode="collaboration", collaboration=dict(profiles={agent: profiles}),
               owner=dict(enabled=True, mode="authenticated", channels=["web", "tui"],
                          identity_mapping={account: account}))
    if "web_endpoints" in registry:
        opa["owner"]["channels"] = ["web"]
        opa["accounts"].pop("tui", None)
        opa["send"]["identities"].pop("tui", None)
    if direct:
        config["extensions"].update(peer_bindings={"collaboration": direct[account]})
        opa["peer_binding"] = "collaboration"
        opa["collaboration"]["wait_seconds"] = 16


def stage_web_owner(stack, run, gateway, account, frontend_port, *, installed=None):
    """Authenticate a single local browser without changing the installed Gateway."""
    token = secrets.token_urlsafe(32)
    path = run / "web-owner.token"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="ascii") as file:
        stack.callback(path.unlink, missing_ok=True)
        file.write(token)
    gateway.update(OPA_LOCAL_ACCOUNT=account, OPA_LOCAL_ORIGIN=f"http://127.0.0.1:{frontend_port}",
                   OPA_LOCAL_DIGEST=sha256(token.encode("ascii")).hexdigest())
    if installed is None:
        shutil.copyfile(hosts.PLUGIN_SOURCE / "web_owner_extension.py",
                        run / "opa-extensions/applications/opa/extension.py")
    elif not (installed / "opa-web/extension.yaml").is_file() and not (installed / "web-dist/opa-session.js").is_file():
        raise ValueError("Install the Web login plugin first: scripts/manual_install.py web")


def configure_calendar(gateway, home):
    """Use only an explicitly configured provider or a personal workspace."""
    gateway.pop("OPA_AGENDA_SCRIPT", None)


def start_release(stack, host, registry, run, home, model, ports):
    account = host.gateway_user
    binding = registry.get("direct_bindings", {}).get(account)
    local_web = bool(ports[3] and registry.get("local_web_owner"))
    web_login = registry.get("web_login") is True
    password = None if web_login else registry.get("password")
    if not web_login and not password:
        raise ValueError("Set the organization password or use --prompt-password")
    profile = hosts.PROFILE
    if (registry["organization"] != "opa-ioa.com"
            or registry["url"] != "https://opa-ioa.com:9000/opa/v1/center"
            or (not binding and registry["relay_url"] != "wss://opa-ioa.com:9001/opa/v1/relay")):
        raise ValueError("The installed release requires the configured opa-ioa.com Center and Relay")
    transport = "direct" if binding else "relay"
    instance = home / (transport + ("-web" if local_web else ""))
    address = collaboration_agent(registry, account)
    options = dict(binding=binding, profiles=registry.get("profiles", {}).get(address, {}),
                   tui_owner=not web_login and "web_endpoints" not in registry)
    password_env = registry.get("password_env")
    fresh = not instance.exists()
    profile.ensure_instance(instance, account, registry["agents"][account],
                            web=local_web, binding=binding, password_env=password_env)
    if fresh and registry.get("direct_verify"):
        # Only change the pristine template of a newly provisioned Direct test instance.
        import yaml
        config = instance / "worker/data/config/config.yaml"
        settings = yaml.safe_load(config.read_text(encoding="utf8"))
        settings.setdefault("memory", {}).setdefault("plugin", {})["default_enabled"] = False
        config.write_text(yaml.safe_dump(settings, allow_unicode=True, sort_keys=False), encoding="utf8")
    registry.setdefault("instances", {})[account] = instance
    return lifecycle.start_installed(
        stack, instance, run, ports, model=model, password=password, options=options,
        password_env=password_env, routes=registry.setdefault("published_routes", {}),
    )


def browser_command(python, port, run, mode):
    command = [str(python), "-B", str(Path(__file__).with_name("open_local_web.py")), str(port), str(run)]
    if mode in ("chrome", "chrome-check"):
        command.extend(["--browser", "chrome"])
    if mode in ("check", "chrome-check"):
        command.append("--check")
    return command


def start_instance(stack, host, registry, runtime, home, model, *, reserved=(), native_root=None, frontend_port=None):
    collaboration = getattr(host, "opa_collaboration", False)
    manual = getattr(host, "mode", "auto") == "manual"
    plain = manual and not collaboration
    if manual and registry.get("direct_bindings"):
        raise ValueError("Manual mode does not support direct bindings")
    if not plain:
        check_collaboration(registry, host.gateway_user, collaboration)
    web_login = registry.get("web_login") is True
    if web_login and not (collaboration and frontend_port and registry.get("local_web_owner") is True
                          and not registry.get("direct_bindings")):
        raise ValueError("Web login requires local Web owner and Center collaboration")
    native_root = native_source(native_root)
    agent_exe, gateway_exe = service_executables()
    if manual and getattr(host, "components", ()):
        for component in host.components:
            if registry.get("personal_web"):
                install(component, home, native_root, personal_web=True)
            else:
                install(component, home, native_root)
    if registry.get("personal_web"):
        check_personal_worker(home)
    send = identities(host.gateway_user, host.swarm_user)
    if not plain and not registry.get("direct_bindings"):
        send.update(relay_url=registry["relay_url"], relay_ca_file=registry["ca_file"])
    password_env = registry.get("password_env", "OPA_TEST_ACCOUNTS_PASSWORD")
    agent_port, web_port = hosts.available_ports(2, reserved=(host.tui_port, *reserved))
    run = runtime / "runs" / uuid4().hex[:12] / host.gateway_user
    if "web_endpoints" in registry:
        registry["web_endpoints"][host.gateway_user] = (frontend_port, run / "web-owner.token")
    # Older signed releases and existing flat profiles cannot be upgraded in place.
    if hosts.PROFILE and not manual and collaboration and not (home / "data").exists():
        manifest = hosts.PROFILE.validate()
        if manifest.get("managed_launch") == 1:
            return start_release(stack, host, registry, run, home, model,
                                 (agent_port, web_port, host.tui_port, frontend_port))
    gateway = hosts.gateway_environment(run, 0, agent_port, host.tui_port, web_port, send, live_registry=None if plain else registry)
    # Web authenticates with the account name; TUI uses its local channel identity.
    import yaml
    config_path = Path(gateway.get("AGENT_GATEWAY_CONFIG_DIR", run / "config")) / "config-gateway.yaml"
    owner_frame_key = None
    if plain:
        config_path.write_text(yaml.safe_dump(dict(extensions=dict(enabled=[], include_package_extensions=False),
                                                   channels=dict(feishu=dict(apps=[])))), encoding="utf8")
        for key in list(gateway):
            if key.startswith("OPA_") or key in ("JIUWENSWARM_HOME", "JIUWENSWARM_DATA_DIR", "PYTHONPATH"):
                gateway.pop(key)
    elif config_path.is_file():
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        opa = config["gateway"]["opa_local_integration"]
        if registry.get("registry_protocol") == "jsonrpc":
            if not web_login and not registry.get("password"):
                raise ValueError("Set the organization password or use --prompt-password")
            opa.update(registry_protocol="jsonrpc", acceptance_ready=True,
                       replace_binding=registry.get("replace_binding") is True)
            config.setdefault("channels", {})["feishu"] = {"apps": []}
            gateway.pop("OPA_TEST_SIGNING_PUBLIC_KEY", None)
            gateway.pop("OPA_INSTANCE_PASSWORD", None)
            gateway.pop("OPA_LOCAL_WEB_LOGIN", None)
            if web_login and not registry.get("web_account_login"):
                gateway["OPA_LOCAL_WEB_LOGIN"] = "1"
            elif not web_login:
                gateway["OPA_INSTANCE_PASSWORD"] = registry["password"]
        opa["accounts"][host.gateway_user] = opa["accounts"]["tui"]
        opa["send"]["identities"][host.gateway_user] = host.gateway_user
        if collaboration:
            configure_collaboration(config, run, registry, host.gateway_user, installed=home if manual else None)
            if frontend_port is not None and registry.get("local_web_owner") is True:
                stage_web_owner(stack, run, gateway, host.gateway_user, frontend_port, installed=home if manual else None)
                if not registry.get("direct_bindings") and registry.get("registry_protocol") == "jsonrpc":
                    owner_frame_key = secrets.token_urlsafe(32)
                    stage_owner_page(Path(config["extensions"]["extension_dirs"]) / "opa_ui", owner_frame_key,
                                     installed=home if manual and not registry.get("web_account_login") else None)
            gateway.pop("JIUWENSWARM_HOME", None)
            gateway.pop("JIUWENSWARM_DATA_DIR", None)
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    token = secrets.token_hex(32)
    gateway.update(extension_environment(run if collaboration else home), JIUWENSWARM_GATEWAY_INTERNAL_TOKEN=token)
    if collaboration:
        configure_calendar(gateway, home)
    if registry.get("direct_bindings"):
        gateway["EXTENSION_INSTALL_DIR"] = str(run / "opa-extensions/packages")
    gateway.pop(password_env, None)
    gateway.pop("JIUWENSWARM_FRONT_EXTENSION", None)
    worker = swarm_environment(home, model, None, grants={},
                               password_env=password_env, install_skills=not manual)
    if collaboration:
        remove_calendar_settings(worker)
    if registry.get("personal_web"):
        lifecycle.personal_environment(gateway, worker, home)
        extensions = worker_package() / "jiuwenswarm/agent_extensions"
        if not (extensions / "opa_bindings/extension.yaml").is_file():
            raise ValueError("Missing personal Web Worker binding extension")
        worker["EXTENSION_DIRS"] = str(extensions)
    if plain:
        for key in list(worker):
            if key.startswith("OPA_") and not key.startswith("OPA_SMOKE_MODEL_"):
                worker.pop(key)
    command = [str(gateway_exe)]
    if not plain:
        gateway["OPA_JIUWENSWARM_VERSION"] = hosts.host_versions.SWARM_VERSION
    for env in (gateway, worker):
        for key in ("OPA_SECRETARY_PERMISSIONS", "OPA_SECRETARY_COMMANDS", "OPA_SECRETARY_OWNER",
                    "OPA_SECRETARY_SKILL_DIR", "OPA_SECRETARY_FILE_GRANTS"):
            env.pop(key, None)
    print(f"Logs: {run}", flush=True)
    print(f"WorkSwarm profile: {home}", flush=True)
    print(f"Gateway Web backend {host.gateway_user}: http://127.0.0.1:{web_port}", flush=True)
    # Use the native source and the Gateway installed in the Worker environment.
    worker["PYTHONPATH"] = os.pathsep.join(map(str, (native_root, hosts.layout.COMMON / "src",
                                                   hosts.layout.WORKER / "src")))
    if hosts.PROFILE:
        if plain:
            gateway["PYTHONPATH"] = str(hosts.GATEWAY_ROOT)
        worker["PYTHONPATH"] = hosts.PROFILE.paths("worker")
    if registry.get("personal_web"):
        worker["PYTHONPATH"] = personal_worker_path(worker["PYTHONPATH"])
    worker_python = agent_exe.with_name(Path(sys.executable).name)
    worker.pop("JIUWENSWARM_FRONT_EXTENSION", None)
    worker.pop("OPA_INSTANCE_PASSWORD", None)
    if not manual and os.name == "nt":
        # Keep SQLite paths ordinary; only the deep bundled file copy needs extended paths.
        catalog = home / "data/agent/workspace/skills/workswarm-builtin"
        source = native_root / "jiuwenswarm/resources/agent/workspace/skills/workswarm-builtin"
        if source.is_dir() and not catalog.exists():
            shutil.copytree("\\\\?\\" + str(source.resolve()), "\\\\?\\" + str(catalog.resolve()))
    if not manual:
        subprocess.run([str(worker_python), "-m", "opa_tool.install_owner"], env=worker, check=True, timeout=300)
    if manual:
        # Native 0.2.11 copies the bundled catalog at first boot only if the directory is absent.
        # Reserve an empty catalog without writing a manifest or replacing user installations.
        catalog = home / "data/profile/agent/workspace/skills/workswarm-builtin"
        catalog.mkdir(parents=True, exist_ok=True)
    if manual or registry.get("direct_verify"):
        # Start new manual and disposable verification profiles without background memory requests.
        worker_config = home / "data/config/config.yaml"
        if not worker_config.exists():
            template = native_root / "jiuwenswarm/resources/config.yaml"
            settings = yaml.safe_load(template.read_text(encoding="utf-8"))
            settings.setdefault("memory", {}).setdefault("plugin", {})["default_enabled"] = False
            if manual:
                settings["memory"]["engine"] = "none"
            if registry.get("personal_web"):
                lifecycle.personal_settings(settings)
            with worker_config.open("x", encoding="utf-8") as stream:
                yaml.safe_dump(settings, stream, allow_unicode=True, sort_keys=False)
        if registry.get("personal_web"):
            saved = yaml.safe_load(worker_config.read_text("utf8"))
            perms = saved.get("permissions", {})
            if (perms.get("enabled") is not True or perms.get("mode") != "auto"
                    or saved.get("memory", {}).get("engine") != "none"):
                raise ValueError("Incompatible Work profile. Use a new --swarm-user")
    published = None
    if not plain and not web_login and registry.get("registry_protocol") == "jsonrpc":
        published = (config_path.parent / "opa-ready", registry.setdefault("published_routes", {}))
    children = lifecycle.start_services(
        stack, run, host.gateway_user, host.swarm_user,
        ([str(agent_exe), "--port", str(agent_port)], worker, agent_port),
        ([*command, "--port", str(web_port)], gateway, host.tui_port),
        published=published,
    )
    if plain:
        print("Manual host ready without OPA integration", flush=True)
    if frontend_port is not None:
        dist = None
        if owner_frame_key:
            dist = stage_owner_bridge(native_root, run, owner_frame_key, personal_web=registry.get("personal_web", False))
        frontend = start_frontend(stack, native_root, registry, run, frontend_port, web_port, dist=dist)
        children.append((f"{host.gateway_user} Web", frontend))
        if getattr(host, "open_web", False):
            python = agent_exe.with_name(Path(sys.executable).name)
            command = browser_command(python, frontend_port, run, host.open_web)
            browser_env = os.environ.copy()
            remove_calendar_settings(browser_env)
            for key in (password_env, "OPA_INSTANCE_PASSWORD", "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN",
                        "OPA_BINDING_KEY", "OPA_BINDING_DIR", "OPA_BINDING_MODE"):
                browser_env.pop(key, None)
            host.browser = subprocess.Popen(command, env=browser_env)
            stack.callback(hosts.stop_manual, host.browser)
    return tuple(children)


def tui_arguments(host, client):
    return [*client, "--url", f"ws://127.0.0.1:{host.tui_port}/tui", "--session", f"opa-{host.swarm_user}"]


def open_tui(stack, registry, command, *, creationflags=0):
    env = os.environ.copy()
    env.pop(registry.get("password_env", "OPA_TEST_ACCOUNTS_PASSWORD"), None)
    env.pop("OPA_INSTANCE_PASSWORD", None)
    tui = subprocess.Popen(command, env=env, creationflags=creationflags)
    stack.callback(hosts.stop, tui)
    return tui
