"""Verify a release before using its installer. No OPA source imports or editable installs."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS.parent))
from verify import check_gateway, verify


def extract(archive, expected, publisher, dest):
    raw = archive.read_bytes()
    if sha256(raw).hexdigest() != expected.lower():
        raise ValueError("OPA ZIP SHA256 mismatch")
    with ZipFile(BytesIO(raw)) as z:
        seen = set()
        for item in z.infolist():
            name = item.filename
            path = PureWindowsPath(name)
            if (path.anchor or ":" in name or "\\" in name or ".." in path.parts
                    or any(part.endswith((" ", ".")) for part in path.parts)
                    or path.is_reserved() or name.casefold() in seen or path.as_posix() != name):
                raise ValueError(f"Invalid ZIP member: {name}")
            seen.add(name.casefold())
        z.extractall(dest)
    manifest = verify(dest, publisher)
    from lifecycle import check_platform
    check_platform(manifest["platform"], manifest["python"])
    return manifest


def personal_options(args, manifest):
    if not args.personal_web:
        if args.worker_gateway_root:
            raise ValueError("--worker-gateway-root requires --personal-web")
        return [], {}
    from lifecycle import worker_gateway
    pin = manifest.get("worker_dependency")
    if not pin or not args.worker_gateway_root or manifest.get("managed_launch") != 1:
        raise ValueError("--personal-web requires a matching ZIP and Worker SDK")
    sdk = worker_gateway(args.worker_gateway_root, pin)
    # Dependencies-only profiles must not register plugins or enable login.
    options = [] if args.dependencies_only else ["--personal-web", "--worker-gateway-root", sdk]
    return options, dict(personal_web=True, worker_gateway_root=sdk, worker_dependency=pin)


def install(args):
    home = args.home.resolve()
    if home.exists():
        raise FileExistsError(f"Choose a new acceptance directory: {home}")
    home.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=home.parent, prefix="opa-verify-") as temp:
        bundle = Path(temp) / "bundle"
        manifest = extract(args.zip, args.sha256, args.publisher, bundle)
        extra, profile = personal_options(args, manifest)
        sys.path.insert(0, str(bundle))
        from install import host, unpack

        gateway = (check_gateway(args.gateway, manifest, bundle)
                   if manifest.get("gateway_patch") or manifest.get("gateway_branch")
                   else host(args.gateway, manifest["gateway"]))
        swarm = host(args.native, manifest["jiuwenswarm"])
        worker = str(args.worker_python.absolute())
        if manifest.get("worker_gateway"):
            subprocess.run([worker, "-I", "-B", str(SCRIPTS / "check_source_origin.py"),
                            "--worker-commit", manifest["worker_gateway"]], check=True)
        # The ZIP verifier above is trusted project code. Only now run package code.
        home.mkdir()
        try:
            instance = home / "instance"
            legacy_unpack = args.dependencies_only and manifest.get("managed_launch") != 1
            if legacy_unpack:
                # No registration, Skill sync, Gateway deployment or browser login.
                for role in ("worker", "gateway"):
                    unpack(role, instance / role)
            bundle.rename(home / "bundle")
            if not legacy_unpack:
                subprocess.run([sys.executable, "-I", "-B", str(home / "bundle/install.py"),
                    "--publisher", args.publisher, "--home", str(instance), "--target", "all",
                    "--dependencies-only" if args.dependencies_only else "--web",
                    "--gateway-root", gateway, "--gateway-python", sys.executable,
                    "--swarm-root", swarm, "--worker-python", worker, *extra], check=True, timeout=175)
            info = dict(archive=args.sha256.lower(), publisher=args.publisher.lower(), gateway=gateway,
                        swarm=swarm, gateway_python=sys.executable, worker_python=worker,
                        dependencies_only=args.dependencies_only, worker_gateway=manifest.get("worker_gateway"), **profile)
            (home / "acceptance.json").write_text(json.dumps(info, indent=2), encoding="utf8")
        except BaseException:
            home.rename(Path(temp) / "failed")
            raise
    print(f"Verified ZIP for Gateway {manifest['gateway'][:9]} and Jiuwenswarm {manifest['jiuwenswarm'][:9]}")
    print(f"Acceptance ready at {home}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("zip", "home", "gateway", "native", "worker-python"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--publisher", required=True)
    parser.add_argument("--dependencies-only", action="store_true")
    parser.add_argument("--personal-web", action="store_true")
    parser.add_argument("--worker-gateway-root", type=Path)
    install(parser.parse_args())
