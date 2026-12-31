"""Offline installer. Run with a trusted Python and a verified distribution."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
from launch import settings
from lifecycle import check_platform, publish_instance
from verify import check_gateway, verify


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8")


def host(path, expected, *, manifest=None):
    if not path:
        raise ValueError("Missing host checkout")
    path = path.resolve(strict=True)
    if manifest and (manifest.get("gateway_patch") or manifest.get("gateway_branch")):
        return check_gateway(path, manifest, ROOT)
    def git(*args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()
    if Path(git("rev-parse", "--show-toplevel")).resolve() != path or git("rev-parse", "HEAD") != expected:
        raise ValueError(f"Expected {expected} at {path}")
    return str(path)


def unpack(role, dest):
    if (ROOT / "python/sources").is_dir():
        packages = {"gateway": ("opa_gateway_plugins", "opa_service"),
                    "worker": ("opa_tool", "opa_plugin", "opa_owner_plugin")}
        for package in (*packages[role], "opa_tool_common"):
            shutil.copytree(ROOT / "python/sources" / package, dest / "lib" / package)
    # The allowlisted wheels contain only site-packages payloads, no data relocation or scripts.
    for name in json.loads((ROOT / f"python/{role}.lock").read_bytes()):
        with ZipFile(ROOT / name) as wheel:
            for member in wheel.namelist():
                if (member.startswith(("/", "\\")) or ".." in member.split("/") or ":" in member
                        or "\\" in member or ".data/" in member or member.endswith(".pth")):
                    raise ValueError(f"Unsupported wheel layout in {name}")
            target = dest / ("vendor" if name.startswith("python/dependencies/") else "lib")
            wheel.extractall(target)
    if role == "gateway" and not (dest / "lib/opa_service/communication/transport.py").is_file():
        raise ValueError("Gateway requires the service with built-in communication")


def gateway(args, home, info):
    config = json.loads((ROOT / "config/relay.json").read_bytes())
    direct = args.profile == "direct"
    dynamic = not args.account
    if bool(args.agent) != bool(args.account) or (direct and (dynamic or not args.binding)):
        raise ValueError("Supply account and agent together. Direct also requires --binding.")
    if not direct and args.binding:
        raise ValueError("Relay does not accept a direct binding")
    if dynamic and args.profiles:
        raise ValueError("Dynamic login discovers profiles from Center")
    if dynamic and not args.web:
        raise ValueError("Choose --web for dynamic login or supply --account and --agent")
    for name in (args.account, args.agent):
        if name and not re.fullmatch("[a-z][a-z0-9.-]{0,62}", name):
            raise ValueError("Invalid account or agent")
    target = home / "gateway"
    shutil.copytree(ROOT / "gateway", target)
    shutil.copytree(ROOT / "config", target / "resources")
    if args.web:
        shutil.copytree(ROOT / "web", target / "web")
        shutil.copyfile(ROOT / "web/extension.py", target / "applications/opa/extension.py")
    if not direct:
        shutil.rmtree(target / "applications/opa_protocol")
    local = args.account or "local-web"
    info["local"] = local
    domain = config["organization"]
    owner = dict(enabled=True, mode="authenticated", channels=["web"])
    settings = dict(enabled=True, adapter="extensions_v2", mode="collaboration", registry_protocol="jsonrpc",
                    organization=domain, organization_center_url=config["organization_center_url"],
                    replace_binding=False, accounts={}, managed_bindings={}, owner=owner, send={})
    if info.get("personal_web"):
        settings["personal_web"] = True
        if args.opa_accounts:
            settings["account_file"] = str(args.opa_accounts.resolve(strict=True))
    if dynamic:
        owner["local_user"] = local
        settings["web_account_login"] = True
    else:
        settings["accounts"][local] = True
        settings["managed_bindings"][local] = dict(organization=domain, agent=args.agent)
        owner["identity_mapping"] = {local: local}
        settings["send"].update(node="gateway-" + local, local_accounts=[local], identities={local: local})
        profiles = json.loads(args.profiles.read_bytes()) if args.profiles else {}
        settings["collaboration"] = dict(profiles={f"{local}/{args.agent}@{domain}": profiles})
    ext = {"gateway": {"enabled": True}}
    if direct:
        spec = json.loads(args.binding.read_bytes())
        if spec["owner"] != "opa" or spec["driver"]["node"] != "gateway-" + local:
            raise ValueError("Direct binding owner or node mismatch")
        for field in ("ca_file", "cert_file", "key_file"):
            path = Path(spec["link_auth"][field])
            if not path.is_absolute() or not path.is_file():
                raise ValueError(f"Missing {field}")
        settings["peer_binding"] = "collaboration"
        ext["peer_bindings"] = {"collaboration": spec}
    else:
        settings["send"]["relay_url"] = config["relay_url"]
    dump(target / "settings.json", dict(peer={"mode": "plugin"}, extensions=ext,
         gateway=dict(agent_client={"type": "opa"}, opa_local_integration=settings),
         channels={"feishu": {"apps": []}}))


def run(home, role, info, action):
    subprocess.run([info[role + "_python"], "-I", "-B", str(home / "launch.py"), action],
                   cwd=home, check=True, timeout=150)


def install(args):
    if getattr(args, "personal_web", False):
        if (args.dependencies_only or args.target != "all" or not args.web or args.profile != "relay"
                or args.existing_config or args.binding or args.profiles):
            raise ValueError("--personal-web requires a new --target all --web Relay installation")
    elif getattr(args, "opa_accounts", None) or getattr(args, "worker_gateway_root", None):
        raise ValueError("--opa-accounts and --worker-gateway-root require --personal-web")
    manifest = verify(ROOT, args.publisher)
    check_platform(manifest["platform"], manifest["python"])
    if args.dependencies_only and (args.web or args.existing_config or args.binding or args.profiles
                                   or args.account or args.agent or args.profile != "relay"):
        raise ValueError("--dependencies-only cannot configure an application or login")
    if args.existing_config:
        if args.target != "gateway" or args.web:
            raise ValueError("--existing-config requires --target gateway without --web")
        if not args.gateway_python or args.gateway_python.absolute() != Path(sys.executable).absolute():
            raise ValueError("Run install.py with the same interpreter as --gateway-python")
        root = host(args.gateway_root, manifest["gateway"], manifest=manifest)
        sys.path.insert(0, root)
        from existing import integrate
        return integrate(args, manifest, gateway, unpack, run)
    if args.uninstall or args.dry_run or args.gateway_data_dir:
        raise ValueError("Existing-instance options require --existing-config")
    home = args.home.resolve()
    if home.exists() or home.is_relative_to(ROOT):
        raise ValueError("Choose a NEW instance directory outside the distribution")
    roles = ["gateway", "worker"] if args.target == "all" else [args.target]
    info = dict(platform=manifest["platform"], roles=roles, profile=args.profile, web=args.web, version=manifest["version"],
                digest=sha256((ROOT / "checksums.sha256").read_bytes()).hexdigest())
    if getattr(args, "personal_web", False):
        info["personal_web"] = True
        if not args.worker_gateway_root or not manifest.get("worker_dependency"):
            raise ValueError("--personal-web requires a matching bundle and --worker-gateway-root")
        from lifecycle import worker_gateway
        pin = manifest["worker_dependency"]
        info.update(worker_gateway_root=worker_gateway(args.worker_gateway_root, pin), worker_dependency=pin)
    if args.web and args.target != "all":
        raise ValueError("Local Web requires --target all")
    for role in roles:
        root = args.gateway_root if role == "gateway" else args.swarm_root
        interpreter = args.gateway_python if role == "gateway" else args.worker_python
        if not interpreter:
            raise ValueError(f"Missing --{role}-python")
        info[role + "_python"] = str(interpreter.absolute())
        info[role + "_root"] = (host(root, manifest["gateway"], manifest=manifest) if role == "gateway"
                                else host(root, manifest["jiuwenswarm"]))
        if home.is_relative_to(Path(info[role + "_root"])):
            raise ValueError("Keep the instance outside host checkouts")
    home.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home.parent, prefix="opa-install-") as temp:
        stage = Path(temp) / "instance"
        stage.mkdir()
        if args.dependencies_only:
            for role in roles:
                unpack(role, stage / role)
            publish_instance(stage, home)
            print("Prepared dependencies in", home)
            return
        for entry in ("launch.py", "lifecycle.py"):
            shutil.copyfile(ROOT / entry, stage / entry)
        for role in roles:
            if role == "gateway":
                gateway(args, stage, info)
            else:
                shutil.copytree(ROOT / "worker", stage / "worker")
                # Native first boot otherwise runs model migrations against resources/config.yaml.
                config = stage / "worker/data/config"
                config.mkdir(parents=True)
                template = Path(info["worker_root"]) / "jiuwenswarm/resources/config.yaml"
                shutil.copyfile(template, config / "config.yaml")
                if args.web:
                    web_config = stage / "frontend/data/config"
                    web_config.mkdir(parents=True)
                    shutil.copyfile(template, web_config / "config.yaml")
            unpack(role, stage / role)
        dump(stage / "instance.json", info)
        for role in roles:
            run(stage, role, info, "check-" + role)
        if "worker" in roles:
            run(stage, "worker", info, "register-worker")
        if "gateway" in roles:
            settings(stage / "gateway", stage / "gateway/config", installed=home / "gateway")
        publish_instance(stage, home)
    print("Installed", ", ".join(roles), "in", home)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=["gateway", "worker", "all"], default="all")
    parser.add_argument("--publisher", required=True)
    parser.add_argument("--profile", choices=["relay", "direct"], default="relay")
    for flag in ("home", "gateway-root", "gateway-python", "swarm-root", "worker-python", "binding", "profiles"):
        parser.add_argument("--" + flag, type=Path, required=flag == "home")
    parser.add_argument("--web", action="store_true")
    parser.add_argument("--worker-gateway-root", type=Path, help="Jiuwenswarm pinned SDK checkout")
    parser.add_argument("--personal-web", action="store_true", help="Unified personal Web, new Work profile with auto permissions")
    parser.add_argument("--opa-accounts", type=Path, help="Private per-account policies (JSON)")
    parser.add_argument("--dependencies-only", action="store_true")
    parser.add_argument("--existing-config", type=Path, help="Merge with a native config-gateway.yaml")
    parser.add_argument("--gateway-data-dir", type=Path, help="Native host's AGENT_GATEWAY_DATA_DIR")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true")
    action.add_argument("--uninstall", action="store_true")
    parser.add_argument("--account")
    parser.add_argument("--agent")
    install(parser.parse_args())


if __name__ == "__main__":
    main()
