"""Install and run one personal OPA Web instance on Windows or Linux."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from opa_config import CONFIG, configure_server, export_ca, model_config, server_config

SCRIPTS = ROOT.parent / "OPA-installer/scripts"
HOME = ROOT / ".test-runtime/web"
WINDOWS = sys.platform == "win32"


def install(args):
    if HOME.exists():
        raise SystemExit(f"Already installed at {HOME}. Run opa.py start.")
    archive = args.plugin_zip.resolve(strict=True)
    if not archive.is_file() or archive.suffix.lower() != ".zip":
        raise ValueError("Specify a ZIP file with --plugin-zip")
    server = server_config()
    env = dict(os.environ, OPA_HOST_HOME=str(ROOT))
    if WINDOWS:
        # Let Windows PowerShell discover its own modules when invoked from PowerShell 7.
        env.pop("PSMODULEPATH", None)
        command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                   "-File", SCRIPTS / "setup_workspace.ps1", "-AcceptanceRoot", ROOT,
                   "-PluginZip", archive, "-InstanceHome", HOME, "-PersonalWeb", "-SkipTui"]
    elif sys.platform == "linux":
        command = ["uv", "run", "--no-project", "--python", "3.12", "--with", "cryptography",
                   "python", "-I", "-B", SCRIPTS / "linux_release.py", "setup",
                   "--plugin-zip", archive, "--instance-home", HOME, "--personal-web", "--skip-tui"]
    else:
        raise SystemExit("Use Windows or Linux")
    if args.fingerprint_file:
        command.extend(["-FingerprintFile" if WINDOWS else "--fingerprint-file",
                        args.fingerprint_file.resolve(strict=True)])
    pending = HOME.parent / "server.pending"
    HOME.parent.mkdir(parents=True, exist_ok=True)
    pending.touch()
    subprocess.run(command, check=True, env=env)
    configure_server(HOME, server)
    pending.unlink()
    print("Ready. Run opa.py start.")


def manage(args):
    receipt = HOME / "acceptance.json"
    if not receipt.is_file():
        raise SystemExit("Run opa.py setup --plugin-zip PATH first.")
    python = Path(json.loads(receipt.read_bytes())["gateway_python"])
    if Path(sys.executable).absolute() != python.absolute():
        if os.environ.get("OPA_QUICKSTART_CHILD"):
            raise RuntimeError("Unexpected Gateway interpreter")
        subprocess.run([python, "-I", "-B", "-u", Path(__file__).resolve(), *sys.argv[1:]],
                       env=dict(os.environ, OPA_QUICKSTART_CHILD="1"), check=True)
        return
    sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parent)]
    import lifecycle
    from release_profile import Profile, validate_install

    home = HOME / "instance"
    if args.action == "status":
        print(json.dumps(lifecycle.status(home)))
        return
    if args.action == "stop":
        return lifecycle.request_stop(home)
    if (HOME.parent / "server.pending").exists():
        raise ValueError("Server setup was interrupted. Check the installation before starting.")
    model = model_config()
    os.environ["OPA_HOST_HOME"] = str(ROOT)
    os.environ["OPA_ACCEPTANCE_HOME"] = str(HOME)
    profile = Profile(HOME)
    home = validate_install(profile)
    run = home / "runs" / uuid4().hex[:12]
    ports = (*lifecycle.available_ports(3, reserved=[args.web_port]), args.web_port)
    with ExitStack() as stack:
        children = lifecycle.start_installed(stack, home, run, ports, model=model)
        print(f"Web: http://127.0.0.1:{args.web_port}/", flush=True)
        browser = subprocess.Popen(
            [profile.worker, "-I", "-B", SCRIPTS / "open_local_web.py", str(args.web_port),
             run, "--browser", args.browser], cwd=home, env=lifecycle.clean_environment(None))
        stack.callback(lifecycle.stop_manual, browser)
        lifecycle.supervise(children, browser=browser, run=run)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="action")
    ca = commands.add_parser("export-ca", help="Export the pinned opa-ioa.com test CA from a ZIP")
    ca.add_argument("--plugin-zip", type=Path, required=True)
    ca.add_argument("--output", type=Path, default=CONFIG / "opa-ioa-ca.crt")
    setup = commands.add_parser("setup", help="Install an explicitly selected signed ZIP")
    setup.add_argument("--plugin-zip", type=Path, required=True)
    setup.add_argument("--fingerprint-file", type=Path)
    start = commands.add_parser("start", help="Start the instance and open the OPA login page")
    start.add_argument("--browser", choices=("edge", "chrome"), default="edge" if WINDOWS else "chrome")
    start.add_argument("--web-port", type=int, default=18884)
    commands.add_parser("status")
    commands.add_parser("stop")
    args = parser.parse_args()
    if args.action == "export-ca":
        export_ca(args.plugin_zip, args.output)
    elif args.action == "setup":
        install(args)
    else:
        if args.action == "start" and not 1 <= args.web_port <= 65535:
            parser.error("Expected --web-port in 1..65535")
        manage(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
    except (ValueError, RuntimeError, OSError) as error:
        raise SystemExit(str(error)) from None
