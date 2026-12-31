"""Supervise one instance. This file also ships in the standalone distribution."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import signal
import shutil
import tempfile
import socket
import subprocess
import sys
import re
from uuid import uuid4
import time


# V2 assembles Core synchronously on the listener event loop. Use the
# supervisor's one bounded startup budget for both readiness checks.
GATEWAY_START_SECONDS = 300


def check_platform(target, python="3.12"):
    import platform
    import sysconfig

    actual = sysconfig.get_platform().replace("-", "_").lower()
    if (actual not in ("win_amd64", "linux_x86_64", "linux_aarch64") or actual != target
            or python != "3.12" or sys.version_info[:2] != (3, 12) or sys.implementation.name != "cpython"):
        raise ValueError(f"Expected matching CPython 3.12 release for {actual}, got {target} / {python}")
    if actual.startswith("linux_"):
        libc, version = platform.libc_ver()
        if libc != "glibc" or tuple(map(int, version.split(".")[:2])) < (2, 17):
            raise ValueError("The bundled Linux wheels require glibc >= 2.17")


def available_ports(count, *, reserved=()):
    with ExitStack() as stack:
        for port in reserved:
            listener = stack.enter_context(socket.socket())
            try:
                listener.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"Cannot reserve local test port {port}") from exc
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in sockets]


def wait_until(process, description, ready, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"{description} exited with code {code}")
        if ready():
            return
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for {description}")


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def stop_manual(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        return
    if os.name == "nt" and process.poll() is None:
        try:
            subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    stop(process)


def worker_ready(log_path):
    text = log_path.read_text(encoding="utf-8", errors="replace")
    for line in reversed(text.splitlines()):
        if "runtime FAILED; restarting worker:" in line:
            raise RuntimeError(f"WorkSwarm worker failed: {line.split('restarting worker:', 1)[1].strip()}. Log: {log_path}")
    return "runtime worker agent_ready" in text


def wait_for_worker(agent, log, timeout=360):
    """Consume this launch's Front log once. IPC alone cannot accept agent requests."""
    phase = "waiting for IPC"
    pending = b""
    started = time.monotonic()
    with log.open("rb") as stream:
        def ready():
            nonlocal phase, pending
            pending += stream.read()
            lines = pending.split(b"\n")
            pending = lines.pop()
            for line in lines:
                if b"runtime FAILED; restarting worker:" in line:
                    reason = line.split(b"restarting worker:", 1)[1].decode("utf8", "replace").strip()
                    raise RuntimeError(f"WorkSwarm worker failed: {reason}. Log: {log}")
                if b"runtime worker agent_ready" in line:
                    print(f"Worker agent_ready after {time.monotonic()-started:.1f}s", flush=True)
                    return True
                if b"runtime worker ipc ready" in line:
                    phase = "IPC connected, waiting for agent_ready"
                elif b"worker bring-up failed:" in line:
                    phase = "native Worker bring-up failed, waiting for supervisor"
                elif b"spawning runtime worker:" in line:
                    phase = "starting Worker and checking deployment identity"
                else:
                    continue
                print(f"Worker: {phase} ({time.monotonic()-started:.1f}s)", flush=True)
            return False

        try:
            wait_until(agent, "WorkSwarm worker", ready, timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(f"Worker timed out after {timeout}s ({phase}). Log: {log}") from exc


def spawn_logged(stack, command, env, log_path, *, request=None, cwd=None):
    with log_path.open("wb") as stream:
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.PIPE if request is not None else subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
    stack.callback(stop_manual, process)
    if request is not None:
        with process.stdin:
            process.stdin.write(json.dumps(request).encode("utf8"))
    return process


def start_service(stack, command, env, log_path, port, *, request=None):
    process = spawn_logged(stack, command, env, log_path, request=request)
    wait_until(process, log_path.stem, lambda: listening(port), timeout=GATEWAY_START_SECONDS if log_path.stem == "gateway" else 120)
    return process


def check_children(children):
    for name, process in children:
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"{name} exited with code {code}")


def start_services(stack, run, account, worker_name, worker, gateway, *, published=None,
                   request=None):
    """Both installed and native hosts use this ordering and this cleanup stack."""
    log = run / "agentserver.log"
    agent = start_service(stack, worker[0], worker[1], log, worker[2])

    # 0.2.11 only reports readiness on the initial connection.ack.
    wait_for_worker(agent, log)
    opts = {} if request is None else {"request": request}
    gw = start_service(stack, gateway[0], gateway[1], run / "gateway.log", gateway[2], **opts)
    if published is not None:
        ready, routes = published
        wait_until(gw, "Registry profile publication", ready.is_file, timeout=35)
        tenant = ready.read_text(encoding="utf8")
        route, _, suffix = tenant.partition("/")
        if not re.fullmatch(r"r-[0-9a-f]{32}", route) or suffix != f"{account}/gateway-{account}":
            raise RuntimeError("Registry published the wrong account or route")
        routes[account] = tenant
        print(f"Verified online profile for {account}", flush=True)
    return [(f"{worker_name} worker", agent), (f"{account} Gateway", gw)]


def clean_environment(password_env):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("OPA_LOCAL_", "OPA_SECRETARY_", "OPA_SMOKE_MODEL_")) or key in (
            password_env, "OPA_INSTANCE_PASSWORD", "OPA_TEST_ACCOUNTS_PASSWORD",
            "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN", "JIUWENSWARM_FRONT_EXTENSION", "PYTHONPATH",
        ):
            env.pop(key, None)
    return env


def worker_gateway(root, commit):
    """Scope Jiuwenswarm's pinned SDK to the Worker only."""
    root = Path(root).resolve(strict=True)
    git = ["git", "-C", str(root)]
    top, head = subprocess.check_output([*git, "rev-parse", "--show-toplevel", "HEAD"],
                                        encoding="utf8").splitlines()
    if (Path(top).resolve() != root or head != commit
            or subprocess.run([*git, "diff", "--quiet", "HEAD", "--", "agent_gateway"]).returncode):
        raise ValueError(f"Expected clean Worker dependency {commit} at {root}")
    return str(root)


def personal_settings(settings):
    """Only for a new, explicitly selected personal Web Work profile."""
    # The personal installer reserializes YAML. Apply the managed model rule
    # here while the configuration is still structured, before indentation changes.
    for client in _managed_model_clients(settings):
        client["use_shared_llm_http_client"] = False
    permissions = settings["permissions"]
    permissions.update(enabled=True, mode="auto")
    for name in ("opa_find", "opa_send", "opa_task", "opa_reply", "opa_close", "opa_notify",
                 "workspace_read", "workspace_tool", "secretary_read"):
        permissions["tools"][name] = "allow"
    for name in ("secretary_write", "secretary_external", "secretary_command"):
        permissions["tools"][name] = "ask"
    memory = settings.setdefault("memory", {})
    memory.setdefault("plugin", {})["default_enabled"] = False
    memory["engine"] = "none"


def personal_environment(gateway, worker, home):
    import secrets
    # No persistent shared key. E2A avoids assuming POSIX grant directory permissions on Windows.
    grants = dict(OPA_BINDING_KEY=secrets.token_hex(32), OPA_BINDING_MODE="e2a")
    for env in (gateway, worker):
        env.pop("OPA_BINDING_DIR", None)
        env.update(grants)
    if not gateway.get("OPA_CALENDAR_BINDINGS") and not gateway.get("OPA_WORKSPACE_HOME"):
        private = home.resolve() / "personal-resources"
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        if private.is_symlink() or (os.name != "nt" and private.stat().st_mode & 0o077):
            raise ValueError("Expected a private personal-resources directory")
        gateway["OPA_WORKSPACE_HOME"] = str(private)


def _managed_model_clients(settings):
    for entry in settings.get("models", {}).get("defaults", []):
        client = entry.get("model_client_config", {})
        if (entry.get("model_id") == "mdl_default_primary" and client.get("api_base") == "${API_BASE}"
                and client.get("api_key") == "${API_KEY}" and "use_shared_llm_http_client" not in client):
            yield client


def isolate_model_connections(path):
    """Worker startup probes and agent turns can run on different asyncio loops.

    The pinned Core pools AsyncOpenAI by endpoint and credential only. Scope
    HTTP clients to requests on the managed model, preserving explicit choices.
    """
    if not path.is_file():
        return
    raw = path.read_bytes()
    text = raw.decode("utf8")
    if "${API_BASE}" not in text:
        return
    import yaml
    settings = yaml.safe_load(text) or {}
    for client in _managed_model_clients(settings):
        # Edit only the native template line. Preserve comments, CRLF and user settings.
        marker = b"        api_base: ${API_BASE}"
        if raw.count(marker) != 1:
            raise ValueError("Ambiguous managed model configuration")
        newline = b"\r\n" if b"\r\n" in raw else b"\n"
        updated = raw.replace(marker, b"        use_shared_llm_http_client: false" + newline + marker)
        client["use_shared_llm_http_client"] = False
        if yaml.safe_load(updated) != settings:
            raise ValueError("Unexpected managed model layout")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            stream.write(updated)
        pending = Path(stream.name)
        try:
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
        return


def configure_model(worker, env, model):
    """Use variable references so the model key stays out of the generated .env."""
    config = worker / "data/config"
    config.mkdir(parents=True, exist_ok=True)
    isolate_model_connections(config / "config.yaml")
    for name, value in model.items():
        env[name] = env["OPA_SMOKE_MODEL_" + name] = value
    path = config / ".env"
    if not path.exists():
        with path.open("x", encoding="utf8") as stream:
            for name in model:
                stream.write(f"{name}=${{OPA_SMOKE_MODEL_{name}}}\n")


def publish_instance(stage, home):
    """Allow temporary Windows file locks to clear without merging or replacing an instance."""
    for attempt in range(6):
        if home.exists():
            raise FileExistsError(home)
        try:
            stage.rename(home)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == 5 or home.exists():
                raise
            time.sleep(0.05 * 2 ** attempt)


def extended_path(path):
    root = str(path.resolve())
    if os.name != "nt" or root.startswith("\\\\?\\"):
        return path.resolve()
    return Path("\\\\?\\UNC\\" + root[2:] if root.startswith("\\\\") else "\\\\?\\" + root)


def install_catalog(source, skills, register):
    """Publish a complete native catalog without merging into a user's directory."""
    catalog = skills / source.name
    if catalog.exists():
        if not (catalog / "SKILL.md").is_file():
            raise RuntimeError(f"Incomplete builtin catalog, existing contents preserved: {catalog}")
        return
    state_path = skills / "skills_state.json"
    if state_path.exists():
        state = json.loads(state_path.read_bytes())
        if not isinstance(state, dict) or not isinstance(state.get("installed_plugins", []), list):
            raise ValueError(f"Invalid skill state: {state_path}")
    with tempfile.TemporaryDirectory(dir=extended_path(skills), prefix=".opa-builtin-") as tmp:
        staged = Path(tmp) / source.name
        shutil.copytree(extended_path(source), staged)
        if not (staged / "SKILL.md").is_file():
            raise ValueError(f"Missing builtin catalog manifest: {source}")
        publish_instance(staged, extended_path(catalog))
    register(skills, [source.name])
    state = json.loads(state_path.read_bytes())
    if not any(item.get("name") == source.name and item.get("source", item.get("marketplace")) == "builtin"
               for item in state.get("installed_plugins", []) if isinstance(item, dict)):
        raise RuntimeError(f"Native skill registration failed: {catalog}")


def prepare_builtin_catalog(home, info, env):
    if os.name != "nt" or not info.get("worker_root"):
        return
    worker = home / "worker"
    skills = worker / "data/profile/agent/workspace/skills"
    source = Path(info["worker_root"]) / "jiuwenswarm/resources/agent/workspace/skills/workswarm-builtin"
    if not source.is_dir() or (skills / source.name / "SKILL.md").is_file():
        return
    skills.mkdir(parents=True, exist_ok=True)
    print("Installing native WorkSwarm skill catalog", flush=True)
    setup_env = dict(env, JIUWENSWARM_HOME=str(worker), JIUWENSWARM_DATA_DIR=str(worker / "data"),
                     JIUWENSWARM_DATA_LAYOUT="legacy", JIUWENSWARM_CONFIG_URL="off")
    subprocess.run([info["worker_python"], "-I", "-B", str(Path(__file__).resolve()),
                    "catalog", info["worker_root"], str(source), str(skills)],
                   env=setup_env, cwd=worker, check=True)


def worker_environment(home, env):
    # WorkSwarm writes external_cli_state outside JIUWENSWARM_DATA_DIR on Windows.
    result = env.copy()
    if os.name == "nt":
        local = home / "worker" / "local-app-data"
        local.mkdir(parents=True, exist_ok=True)
        result["LOCALAPPDATA"] = str(local.resolve())
    return result


def start_installed(stack, home, run, ports, *, password=None, model=None, password_env=None,
                    routes=None, options=None):
    """Start one installed instance. Only the Gateway receives the private stdin payload."""
    info = json.loads((home / "instance.json").read_bytes())
    if set(info["roles"]) != {"gateway", "worker"}:
        raise ValueError("Managed startup requires --target all")
    agent, backend, tui, web = ports
    active = [port for port in ports if port is not None]
    if len(set(active)) != len(active) or any(not 1 <= p <= 65535 for p in active):
        raise ValueError("Expected distinct ports in 1..65535")
    available_ports(0, reserved=active)
    account = info["local"]
    options = dict(options or {})
    local_web = info["web"] and web is not None
    if not password and not local_web:
        raise ValueError("A password or a local Web login is required")
    stack.enter_context(instance_lock(home))
    stack.callback((home / "status.json").unlink, missing_ok=True)
    write_status(home, state="starting", run=str(run))
    run.mkdir(parents=True, exist_ok=False)
    if local_web:
        stack.callback((run / "web-owner.token").unlink, missing_ok=True)
    print(f"Logs: {run}", flush=True)
    print(f"WorkSwarm profile: {home / 'worker'}", flush=True)
    env = clean_environment(password_env)
    worker_env = worker_environment(home, env)
    prepare_builtin_catalog(home, info, worker_env)
    worker_env.update(model or {})
    env.setdefault("GATEWAY_WEB_READY_TIMEOUT_SECONDS", str(GATEWAY_START_SECONDS))
    if model:
        configure_model(home / "worker", worker_env, model)
    for name in list(worker_env):
        if name == "OPA_WORKSPACE_HOME" or name.startswith(("OPA_AGENDA_", "OPA_CALENDAR_")):
            worker_env.pop(name)

    if info.get("personal_web"):
        personal_environment(env, worker_env, home)

    def command(role, action):
        return [info[role + "_python"], "-I", "-B", "-u", str(home / "launch.py"), action,
                "--agent-port", str(agent), "--backend-port", str(backend),
                "--tui-port", str(tui), "--web-port", str(web or 18884)]

    published = None
    if password:
        published = (run / "config/opa-ready", routes if routes is not None else {})
    children = start_services(
        stack, run, account, account,
        (command("worker", "worker"), worker_env, agent),
        (command("gateway", "gateway") + ["--managed"], env, tui),
        published=published,
        request=dict(options, run=str(run), password=password, local_web=local_web),
    )
    if web is not None:
        dist = run / "dist" if local_web else Path(info["worker_root"]) / "jiuwenswarm/channels/web/frontend/dist"
        frontend_env = {k: v for k, v in env.items() if k != "OPA_WORKSPACE_HOME"
                        and not k.startswith(("OPA_BINDING_", "OPA_CALENDAR_", "OPA_AGENDA_"))}
        frontend = start_service(stack, command("worker", "frontend") + ["--dist", str(dist)],
                                 frontend_env, run / "web.log", web)
        children.append((f"{account} Web", frontend))
    check_children(children)
    write_status(home, state="ready", run=str(run), ports=dict(agent=agent, backend=backend, tui=tui, web=web),
                 worker="ready", gateway="ready", opa="online" if password else "awaiting_login",
                 route=published[1][account] if published else None,
                 pids={name: child.pid for name, child in children})
    return tuple(children)


def request_stop(home):
    """Signal only this standalone run. Never terminate a PID from a stale status file."""
    current = status(home)
    if current["state"] == "stopped":
        return
    if current["state"] != "ready":
        raise RuntimeError("Startup in progress. Use Ctrl+C in the launching terminal.")
    run = Path(current["run"]).resolve()
    if run.parent != (home / "runs").resolve() or not re.fullmatch("[a-f0-9]{12}", run.name):
        raise RuntimeError("Stop this instance through its external supervisor")
    (run / "stop.request").touch()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if status(home).get("run") != current["run"]:
            return
        time.sleep(0.2)
    raise TimeoutError("The supervisor did not confirm shutdown")


def supervise(children, *, browser=None, tui=None, run=None):
    while run is None or not (run / "stop.request").exists():
        check_children(children)
        for name, client in (("Browser", browser), ("TUI", tui)):
            if client is not None and client.poll() is not None:
                if client.returncode:
                    raise RuntimeError(f"{name} exited with code {client.returncode}")
                return
        time.sleep(0.5)


@contextmanager
def instance_lock(home):
    # OS lock is released even when the supervisor is interrupted.
    with (home / ".launch.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Instance already running: {home}") from exc
        yield


def status(home):
    try:
        with instance_lock(home):
            return {"state": "stopped"}
    except RuntimeError:
        try:
            return json.loads((home / "status.json").read_bytes())
        except FileNotFoundError:
            return {"state": "starting"}


def write_status(home, **state):
    tmp = home / ("status-" + uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(state), encoding="utf8")
    tmp.replace(home / "status.json")


def browser_options(channel, applications=Path("/Applications")):
    """Playwright only looks for the standard app name. Finder may add a number."""
    default = {"channel": channel}
    if sys.platform != "darwin" or channel != "chrome" or (applications / "Google Chrome.app").exists():
        return default
    candidates = [path for path in applications.glob("Google Chrome *.app")
                  if re.fullmatch(r"Google Chrome [0-9]+\.app", path.name) and not path.is_symlink()]
    if len(candidates) != 1:
        return default
    app = candidates[0]
    executable = app / "Contents/MacOS/Google Chrome"
    # Only pass a local owner cookie to a verified copy of the requested browser.
    requirement = 'anchor apple generic and identifier "com.google.Chrome" and certificate leaf[subject.OU] = "EQHXZ8M8AV"'
    if not executable.is_file() or executable.is_symlink() or subprocess.run(
            ["/usr/bin/codesign", "--verify", "-R=" + requirement, str(app)], timeout=10).returncode:
        raise RuntimeError("Cannot verify Google Chrome in " + str(app))
    return {"executable_path": str(executable)}


@contextmanager
def browser_temp(run):
    # Playwright's Node driver selects its temp root before chromium.launch().
    if sys.platform != "win32":
        yield
        return
    previous = {key: os.environ.get(key) for key in ("TEMP", "TMP", "TMPDIR")}
    with tempfile.TemporaryDirectory(dir=run.resolve(), prefix="pw-", ignore_cleanup_errors=True) as root:
        try:
            for key in previous:
                os.environ[key] = root
            yield
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def open_owner(port, run, *, check=False, navigate=False, channel="msedge", account=None):
    from playwright.sync_api import Error, sync_playwright

    origin = f"http://127.0.0.1:{port}/"
    token = (run / "web-owner.token").read_text("ascii")
    with browser_temp(run), sync_playwright() as driver:
        browser = driver.chromium.launch(**browser_options(channel), headless=check)
        context = browser.new_context(no_viewport=True, locale="zh-CN")
        context.add_cookies([dict(name="opa_local", value=token, url=origin, httpOnly=True, sameSite="Strict")])
        page = context.new_page()
        if not navigate and not check:
            page.goto(origin, wait_until="domcontentloaded")
            page.wait_for_event("close", timeout=0)
            browser.close()
            return
        skip_guide = page.get_by_test_id("model-setup-guide-skip")
        page.add_locator_handler(skip_guide, lambda: skip_guide.click())
        try:
            page.goto(origin, wait_until="domcontentloaded")
            page.locator('button[data-variant="app:opa"]').click(timeout=45000)
            frame = page.frame_locator('iframe[title="OPA"]')
            if account:
                from playwright.sync_api import expect
                expect(frame.locator("#account")).to_have_text(account, timeout=30000)
                expect(frame.locator("#agentState")).to_have_text("在线", timeout=30000)
                (run / "web-online.ready").touch(exist_ok=False)
                print(f"OPA Web online: {account}", flush=True)
            else:
                frame.locator("#username").wait_for()
                frame.locator("input[autocomplete=current-password]").wait_for()
                print("OPA Web login ready", flush=True)
            if check and navigate:
                page.screenshot(path=run / "login.png")
        except Error:
            if check or account:
                raise
            print("Open OPA from the left navigation.", flush=True)
        if not check and not page.is_closed():
            try:
                page.wait_for_event("close", timeout=0)
            except Error:
                if not page.is_closed():
                    raise
        browser.close()


if __name__ == "__main__" and sys.argv[1:2] == ["catalog"]:
    sys.path.insert(0, sys.argv[2])
    import portalocker
    from jiuwenswarm.common.paths import get_agent_skills_dir
    from jiuwenswarm.common.utils import _update_skills_state_for_builtin

    skills = Path(sys.argv[4])
    if not get_agent_skills_dir().samefile(skills):
        raise RuntimeError("Unexpected native skill directory")
    with portalocker.Lock(str(skills / ".builtin-catalog.lock"), timeout=30):
        install_catalog(Path(sys.argv[3]), skills, _update_skills_state_for_builtin)
