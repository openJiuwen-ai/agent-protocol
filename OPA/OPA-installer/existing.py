"""Add OPA to a stopped, native personal Gateway. No host or venv patch."""
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import tempfile

import portalocker
import yaml
from ruamel.yaml import YAML

from launch import settings

ROOT = Path(__file__).resolve().parent


def digest(data):
    return sha256(data).hexdigest()


def section(obj, key):
    value = obj.setdefault(key, {})
    if not isinstance(value, dict):
        raise ValueError(f"Expected mapping for {key}")
    return value


def read(data):
    rt = YAML()
    rt.preserve_quotes = True
    rt.width = 4096
    rt.indent(mapping=2, sequence=4, offset=2)
    try:
        cfg = rt.load(data.decode("utf-8-sig"))
    except Exception:
        raise ValueError("Cannot edit Gateway YAML safely. Check syntax and duplicate keys.") from None
    if not isinstance(cfg, dict):
        raise ValueError("Expected a Gateway configuration mapping")
    return rt, cfg


def render(rt, cfg, original, expected):
    stream = StringIO()
    rt.dump(cfg, stream)
    text = stream.getvalue()
    if b"\r\n" in original:
        text = text.replace("\n", "\r\n")
    result = text.encode("utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf8")
    if yaml.safe_load(result) != expected:
        raise ValueError("YAML round trip changed unrelated settings. Aborting.")
    return result


def check_plugins(config, package_root, direct):
    """Inspect metadata only. Never execute third-party installers during preflight."""
    from agent_gateway.common.paths import get_application_plugins_dir
    from agent_gateway.extensions.manager import _extension_dir_paths_from_config, _extension_search_path_candidates
    from agent_gateway.extensions.loader import ExtensionLoader

    dirs = [get_application_plugins_dir()]
    for path in _extension_dir_paths_from_config(config):
        dirs.extend(_extension_search_path_candidates(path))
    for base in dirs:
        if not base.is_dir():
            continue
        for child in base.iterdir():
            if not child.is_dir() or not (child / "extension.yaml").is_file():
                continue
            meta = ExtensionLoader.load_manifest(child)
            if meta.get("id") == "opa" or direct and meta.get("id") == "opa-direct":
                raise ValueError(f"Existing OPA application or protocol in {child}")
    if os.path.lexists(package_root / "gateway.opa"):
        raise ValueError("V2 package gateway.opa already exists")
    for pattern in ("*/manifest.json", "*/*/manifest.json"):
        for path in package_root.glob(pattern):
            if json.loads(path.read_bytes()).get("package", {}).get("id") == "gateway.opa":
                raise ValueError(f"Duplicate gateway.opa package at {path}")


def merge(original, addition, direct):
    from agent_gateway.agent_client_mode import read_agent_client_mode
    from agent_gateway.common.config import resolve_env_vars
    from agent_gateway.extensions_v2.config import load_gateway_config

    rt, cfg = read(original)
    effective = resolve_env_vars(yaml.safe_load(original))
    ext = effective.get("extensions", {})
    gw = effective.get("gateway", {})
    if read_agent_client_mode() not in ("", "websocket") or gw.get("agent_client", {}).get("type", "websocket") != "websocket":
        raise ValueError("Gateway already selects a different AgentServer client")
    if "opa_local_integration" in gw or gw.get("opa", {}).get("enabled"):
        raise ValueError("Existing OPA configuration. Refusing to replace it.")
    if effective.get("peer", {}).get("mode", "auto") not in ("auto", "plugin"):
        raise ValueError("peer.mode conflicts with OPA")
    if ext.get("basic_peer") and ext["basic_peer"].get("enabled", True):
        raise ValueError("Active basic_peer would be displaced by OPA")
    bindings = ext.get("peer_bindings", {})
    if any(b.get("owner") == "opa" for b in bindings.values()) or direct and "collaboration" in bindings:
        raise ValueError("Conflicting Peer binding")
    v2 = load_gateway_config(effective)
    if not v2.enabled:
        raise ValueError("Gateway V2 extensions disabled")
    check_plugins(effective, v2.install_dir, direct)
    app_dir = addition["extensions"]["extension_dirs"]
    if ";" in app_dir or "${" in app_dir:
        raise ValueError("Invalid characters in OPA installation path")

    # Apply the same narrow edits to the raw YAML tree and an independent
    # plain mapping interpreted by the host. Do not persist expanded secrets.
    def update(doc):
        extensions = section(doc, "extensions")
        old = extensions.get("extension_dirs", "")
        if not isinstance(old, str):
            raise ValueError("Expected a semicolon-separated extension_dirs string")
        extensions["extension_dirs"] = old + (";" if old else "") + app_dir
        if "enabled" in extensions:
            enabled = extensions["enabled"]
            if not isinstance(enabled, list):
                raise ValueError("Expected an extensions.enabled list")
            for name in (["OPA", "OPA Protocol"] if direct else ["OPA"]):
                if name not in enabled:
                    enabled.append(name)
        if direct:
            section(extensions, "peer_bindings").update(addition["extensions"]["peer_bindings"])
        gateway = section(doc, "gateway")
        section(gateway, "agent_client")["type"] = "opa"
        gateway["opa_local_integration"] = addition["gateway"]["opa_local_integration"]

    # Detach aliases so accidental edits via a shared YAML anchor are detected.
    def detached(value):
        if isinstance(value, dict):
            return {k: detached(v) for k, v in value.items()}
        if isinstance(value, list):
            return [detached(v) for v in value]
        return value

    expected = detached(yaml.safe_load(original))
    update(expected)
    update(cfg)
    return render(rt, cfg, original, expected), v2.install_dir


def restore(original, installed, current):
    if current == installed:
        return original
    rt, cfg = read(current)
    # Three-way rollback. Preserve changes outside the fields owned by OPA.
    def split(value):
        if not isinstance(value, (str, list)):
            raise ValueError("Invalid plugin search paths or allowlist")
        return value.split(";") if isinstance(value, str) else list(value)

    def revert(doc, before, after):
        for key, value in after.items():
            if key in before and before[key] == value:
                continue
            if key in ("extension_dirs", "enabled") and key in doc and doc[key] != value:
                old = split(before[key]) if key in before else []
                added = [item for item in split(value) if item not in old]
                items = split(doc[key])
                for item in added:
                    if items.count(item) != 1:
                        raise ValueError("OPA search paths or allowlist changed")
                    items.remove(item)
                doc[key] = ";".join(items) if key == "extension_dirs" else items
            elif (key not in ("opa_local_integration", "collaboration")
                  and isinstance(value, dict) and isinstance(doc.get(key), dict)):
                revert(doc[key], before.get(key, {}), value)
                if key not in before and not doc[key]:
                    del doc[key]
            elif key in doc and doc[key] == value:
                if key in before:
                    doc[key] = before[key]
                else:
                    del doc[key]
            else:
                raise ValueError(f"OPA setting '{key}' changed since install. Refusing to overwrite.")

    expected = yaml.safe_load(current)
    before, after = yaml.safe_load(original), yaml.safe_load(installed)
    revert(cfg, before, after)
    revert(expected, before, after)
    return render(rt, cfg, current, expected)


def replace_config(path, previous, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink()
            raise
    try:
        shutil.copymode(path, tmp)
        if path.read_bytes() != previous:
            raise ValueError("Gateway configuration changed concurrently")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def bootstrap_entries(gw, destination):
    # V2 may be imported before the application. Both must be autonomous.
    shutil.copyfile(ROOT / "bootstrap.py", gw / "bootstrap.py")
    bootstrap = destination / "bootstrap.py"
    prefix = "import runpy as _opa_runpy\n_opa_runpy.run_path({!r}, run_name={!r})\n"
    entries = [*gw.glob("applications/*/extension.py"), *gw.glob("packages/gateway.opa/*/extension.py")]
    for entry in entries:
        role = "opa_application" if entry.parent.name == "opa" else "opa_extension"
        source = prefix.format(str(bootstrap), role) + entry.read_text("utf8")
        compile(source, str(entry), "exec")
        entry.write_text(source, encoding="utf8")


def uninstall(config, home):
    receipt = json.loads((home / "existing.json").read_bytes())
    if receipt["config"] != str(config) or receipt["home"] != str(home):
        raise ValueError("Receipt does not belong to this instance")
    backup = config.parent / receipt["backup"]
    original = (backup / "original.yaml").read_bytes()
    merged = (backup / "installed.yaml").read_bytes()
    if digest(original) != receipt["before"] or digest(merged) != receipt["after"]:
        raise ValueError("Backup changed")
    package = Path(receipt["packages"]) / "gateway.opa"
    if package.is_symlink() or package.is_junction() or tree_hashes(package) != receipt["files"]:
        raise ValueError("V2 package changed. Refusing to remove it.")
    current = config.read_bytes()
    restored = restore(original, merged, current)
    # Keep retired files for inspection, even when the package root is on another volume.
    retired = backup.name + "-gateway.opa"
    archive = package.parent.parent / retired
    if archive.exists():
        raise FileExistsError(archive)
    package.rename(archive)
    try:
        replace_config(config, current, restored)
    except BaseException:
        archive.rename(package)
        raise
    print("Uninstalled OPA. Retained inactive files:", home, archive, backup)


def tree_hashes(directory):
    files = {}
    for path in directory.rglob("*"):
        if path.is_symlink() or path.is_junction():
            raise ValueError("Unexpected link in installed V2 package")
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        data = path.read_bytes()
        if path.name == "manifest.json":
            # Gateway persists activation state and reformats manifests on first boot.
            manifest = json.loads(data)
            if type(manifest.get("enable")) is bool:
                del manifest["enable"]
            data = json.dumps(manifest, sort_keys=True).encode()
        files[path.relative_to(directory).as_posix()] = digest(data)
    return files


def publish(config, home, payload, packages, original, merged):
    package = packages / "gateway.opa"
    packages.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=packages, prefix=".opa-stage-") as tmp:
        staged = Path(tmp) / "payload" / "gateway.opa"
        shutil.copytree(payload / "gateway/packages/gateway.opa", staged)
        backup = Path(tempfile.mkdtemp(dir=config.parent, prefix=".opa-backup-"))
        try:
            (backup / "original.yaml").write_bytes(original)
            (backup / "installed.yaml").write_bytes(merged)
            receipt = dict(config=str(config), home=str(home), packages=str(packages), backup=backup.name,
                           before=digest(original), after=digest(merged), files=tree_hashes(staged))
            (payload / "existing.json").write_text(json.dumps(receipt, indent=2), encoding="utf8")
            payload.rename(home)
            try:
                staged.rename(package)
                try:
                    replace_config(config, original, merged)
                except BaseException:
                    package.rename(staged)
                    raise
            except BaseException:
                home.rename(payload)
                raise
        except BaseException:
            shutil.rmtree(backup)
            raise
    print("Installed OPA in native Gateway. Backup:", backup)


def integrate(args, manifest, gateway, unpack, run):
    config = args.existing_config.resolve(strict=True)
    home = args.home.resolve()
    if config.name != "config-gateway.yaml" or not config.is_file():
        raise ValueError("Expected an existing config-gateway.yaml")
    if home.is_relative_to(ROOT) or home.is_relative_to(args.gateway_root.resolve()):
        raise ValueError("Keep OPA payload outside the bundle and host checkout")
    if args.gateway_data_dir:
        os.environ["AGENT_GATEWAY_DATA_DIR"] = str(args.gateway_data_dir.resolve(strict=True))
    from agent_gateway.common.config import config_write_lock
    from agent_gateway.common.paths import get_user_workspace_dir

    workspace = get_user_workspace_dir().resolve()
    if not workspace.is_dir():
        raise ValueError("Supply the existing workspace with --gateway-data-dir")
    # Use the native singleton lock without rewriting the Gateway PID record.
    from agent_gateway.gateway_lock import GATEWAY_LOCK_FILENAME
    lock = workspace / (GATEWAY_LOCK_FILENAME + ".lock")
    with portalocker.Lock(str(lock), mode="a+", timeout=0, fail_when_locked=True), config_write_lock(config_path=config):
        if args.uninstall:
            return uninstall(config, home)
        if os.path.lexists(home):
            raise ValueError("Choose a NEW OPA payload directory. Use --existing-config for the existing host.")
        original = config.read_bytes()
        info = dict(platform=manifest["platform"], gateway_root=str(args.gateway_root.resolve()), gateway_python=str(args.gateway_python.absolute()),
                    roles=["gateway"], web=False, profile=args.profile, version=manifest["version"])
        if not args.dry_run:
            home.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=None if args.dry_run else home.parent, prefix="opa-check-") as temp:
            stage = Path(temp)
            gateway(args, stage, info)
            gw = stage / "gateway"
            addition = settings(gw, stage / "preview", installed=home / "gateway")
            merged, packages = merge(original, addition, args.profile == "direct")
            if (not args.gateway_data_dir and not os.getenv("AGENT_GATEWAY_DATA_DIR")
                    and not os.getenv("JIUWENSWARM_DATA_DIR") and config.parent != workspace / "config"
                    and packages.is_relative_to(workspace)):
                raise ValueError("Specify --gateway-data-dir for this external config and relative V2 root")
            if packages.is_relative_to(home) or home.is_relative_to(packages) or packages.is_relative_to(ROOT):
                raise ValueError("Keep V2 root separate from OPA payload and distribution")
            print("Gateway config:", config, "\nApplications:", home / "gateway/applications",
                  "\nV2 package:", packages / "gateway.opa")
            unpack("gateway", gw)
            shutil.copyfile(ROOT / "launch.py", stage / "launch.py")
            (stage / "instance.json").write_text(json.dumps(info), encoding="utf8")
            run(stage, "gateway", info, "check-gateway")
            payload = stage / "payload"
            payload.mkdir()
            target = payload / "gateway"
            target.mkdir()
            for item in ("lib", "vendor", "resources", "applications", "packages"):
                (gw / item).rename(target / item)
            bootstrap_entries(target, home / "gateway")
            if args.dry_run:
                print("Dry run OK. No OPA files deployed.")
                return
            publish(config, home, payload, packages, original, merged)
