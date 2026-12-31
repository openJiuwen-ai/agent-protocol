"""Linux ZIP packaging and isolated host setup for the native acceptance scripts."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import build
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from gateway_source import DEFAULT_SOURCE
from host_versions import MANIFEST, check_pair
from install_archive import extract
from lifecycle import check_platform
from prepare_gateway_checkout import prepare, prepare_worker
from prepare_web import prepare as prepare_web

STORE = ROOT / "dist/.receipts"
PAIR = MANIFEST["current"]


def run(*cmd, cwd=None):
    subprocess.run(cmd, check=True, cwd=cwd, stdout=sys.stderr)


def package(args, platform):
    pins = build.dependency_pins(platform)
    deps = args.wheelhouse or ROOT / "dist/deps" / platform
    deps.mkdir(parents=True, exist_ok=True)
    missing = [n for n in pins if not (deps / n).is_file()]
    if missing:
        with TemporaryDirectory() as tmp:
            requirements = Path(tmp) / "requirements.txt"
            requirements.write_text("".join(
                f"{name.split('-')[0]}=={name.split('-')[1]} --hash=sha256:{pins[name]}\n"
                for name in missing), encoding="ascii")
            run(sys.executable, "-I", "-m", "pip", "download", "--only-binary=:all:", "--no-deps",
                "--platform", "manylinux2014_" + platform.removeprefix("linux_"), "--python-version", "312",
                "--abi", "cp312", "--implementation", "cp", "--require-hashes", "-r", requirements, "-d", deps)
    target = args.output_directory.resolve()
    target.mkdir(parents=True, exist_ok=True)
    rev = build.git("rev-parse", "--short", "HEAD").decode().strip()
    kind = "source" if args.from_source else "wheel"
    archive = target / f"opa-{rev}-{kind}-{platform}-{uuid4().hex[:8]}.zip"
    key = (Ed25519PrivateKey.generate() if args.test_key
           else Ed25519PrivateKey.from_private_bytes(args.key.read_bytes()))
    hashes = build.build(archive, deps, key, None if args.from_source else "HEAD",
                         target_platform=platform, oap_branch=args.oap_branch,
                         gateway_source=args.gateway_source, gateway_root=args.gateway_root)
    data = build.encoded(hashes)
    archive.with_suffix(".json").write_bytes(data)
    STORE.mkdir(parents=True, exist_ok=True)
    (STORE / (hashes["ArchiveSha256"] + ".json")).write_bytes(data)
    return archive, hashes


def fingerprints(args):
    archive = args.plugin_zip.resolve(strict=True)
    if not archive.is_file() or archive.suffix.lower() != ".zip":
        raise ValueError("Specify one ZIP file")
    digest = sha256(archive.read_bytes()).hexdigest()
    if args.publisher or args.archive_sha256:
        if not args.publisher or not args.archive_sha256 or args.fingerprint_file:
            raise ValueError("Supply both fingerprints or a trusted fingerprint file")
        hashes = dict(Publisher=args.publisher, ArchiveSha256=args.archive_sha256)
    else:
        receipt = args.fingerprint_file or STORE / (digest + ".json")
        if not receipt.is_file():
            raise ValueError("No local build record. Supply --fingerprint-file or both trusted fingerprints.")
        hashes = json.loads(receipt.read_text(encoding="utf-8-sig"))
    if hashes["ArchiveSha256"].lower() != digest:
        raise ValueError("ZIP SHA256 mismatch")
    return archive, hashes


def interpreters(args, runtime, gateway, swarm):
    if args.reuse_hosts:
        if not args.gateway_python and not args.worker_python and os.getenv("OPA_ACCEPTANCE_HOME"):
            info = json.loads((Path(os.environ["OPA_ACCEPTANCE_HOME"]) / "acceptance.json").read_bytes())
            args.gateway_python, args.worker_python = Path(info["gateway_python"]), Path(info["worker_python"])
        if not args.gateway_python or not args.worker_python:
            raise ValueError("--reuse-hosts requires both interpreters or an activated ZIP")
        # Do not resolve venv symlinks to their shared system interpreter.
        result = args.gateway_python.absolute(), args.worker_python.absolute()
        if result[0].parent == result[1].parent:
            raise ValueError("Gateway and Worker need separate environments")
        for python in result:
            run("uv", "--no-config", "pip", "check", "--python", python)
        return result
    deps = runtime / ("zip-hosts-" + uuid4().hex[:10])
    deps.mkdir()
    for role in ("gateway", "worker"):
        python = deps / role / "bin/python"
        run("uv", "venv", "--python", "3.12", python.parents[1])
        overrides = deps / (role + ".txt")
        run(python, "-B", SCRIPTS / "host_overrides.py", "--gateway", gateway, "--native", swarm,
            "--role", role, "--output", overrides, "--verified-zip-hosts")
        packages = (["-e", swarm, "playwright"] if role == "worker" else
                    ["-e", gateway, "-r", runtime.parent / "requirements.txt", "aiohttp==3.14.5", "mcp>=1.30,<2"])
        run("uv", "--no-config", "pip", "install", "--python", python, "--no-sources",
            "--overrides", overrides, *packages)
        run("uv", "--no-config", "pip", "check", "--python", python)
    return deps / "gateway/bin/python", deps / "worker/bin/python"


def setup(args, platform):
    runtime = Path(os.environ["OPA_HOST_HOME"]).resolve() / ".test-runtime"
    if args.from_source:
        args.output_directory = runtime / "archives"
        args.test_key = True
        archive, hashes = package(args, platform)
    else:
        archive, hashes = fingerprints(args)
    digest, publisher = hashes["ArchiveSha256"].lower(), hashes["Publisher"].lower()
    with TemporaryDirectory() as tmp:
        manifest = extract(archive, digest, publisher, Path(tmp) / "bundle")
    pin = PAIR["gateway"]
    if (manifest.get("gateway_branch") != pin["oap_branch"] or
            manifest.get("worker_gateway") != pin["worker_dependency"] or
            manifest.get("worker_dependency") != pin["worker_dependency"] or
            manifest.get("jiuwenswarm") != PAIR["jiuwenswarm"]["commit"] or
            manifest.get("managed_launch") != 1):
        raise ValueError("Unexpected host pins in signed ZIP")
    from gateway_source import branch_pin
    selected = branch_pin(pin, manifest["gateway"])
    if args.check_only:
        print(f"Verified {archive} ({platform}, Gateway {selected['revision']})")
        return
    home = (args.instance_home or runtime / ("zip-" + digest[:12])).resolve()
    if home.exists():
        raise FileExistsError(f"Use a new --instance-home or activate the existing instance: {home}")
    runtime.mkdir(parents=True, exist_ok=True)
    gateway = (args.gateway_root or runtime / ("gateway-" + selected["revision"])).resolve()
    swarm = (args.native_root or runtime / ("jiuwenswarm-" + PAIR["jiuwenswarm"]["version"])).resolve()
    sdk = Path(os.getenv("OPA_WORKER_GATEWAY_ROOT") or runtime / ("worker-gateway-" + pin["worker_dependency"][:9])).resolve()
    if args.reuse_hosts and not all(path.is_dir() for path in (gateway, swarm, sdk)):
        raise ValueError("Missing checkout for --reuse-hosts")
    prepare(gateway, args.gateway_source, selected)
    if not swarm.exists():
        run("git", "clone", "--single-branch", "--branch", PAIR["jiuwenswarm"]["ref"],
            "--", args.workswarm_source, swarm)
    check_pair(gateway, swarm, dict(PAIR, gateway=selected))
    prepare_worker(sdk, args.gateway_source, pin["worker_dependency"], args.reuse_hosts)
    if args.personal_web or not args.dependencies_only:
        prepare_web(swarm)
    gp, wp = interpreters(args, runtime, gateway, swarm)
    if not args.skip_tui:
        frontend = swarm / "jiuwenswarm/channels/tui/frontend"
        run("npm", "ci", cwd=frontend)
        run("npm", "run", "build", cwd=frontend)
    flags = ["--dependencies-only"] if args.dependencies_only else []
    if args.personal_web:
        flags += ["--personal-web", "--worker-gateway-root", sdk]
    run(gp, "-I", "-B", SCRIPTS / "install_archive.py", "--zip", archive, "--sha256", digest,
        "--publisher", publisher, "--gateway", gateway, "--native", swarm, "--worker-python", wp,
        "--home", home, *flags)
    run(gp, "-I", "-B", SCRIPTS / "release_profile.py", home)
    if not args.dependencies_only:
        record_default(runtime, home)
    print(f"Installed: {home}")


def record_default(runtime, home):
    runtime.mkdir(parents=True, exist_ok=True)
    pending = runtime / (".selected-" + uuid4().hex)
    pending.write_text(str(home) + "\n", encoding="utf8")
    pending.replace(runtime / "installed-web.txt")

def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(required=True, dest="command")
    release = commands.add_parser("build")
    keys = release.add_mutually_exclusive_group(required=True)
    keys.add_argument("--test-key", action="store_true")
    keys.add_argument("--key", type=Path)
    release.add_argument("--output-directory", type=Path, default=ROOT / "dist")
    release.add_argument("--from-source", action="store_true")
    release.add_argument("--target-platform", choices=["linux_x86_64", "linux_aarch64"])
    install = commands.add_parser("setup")
    selection = install.add_mutually_exclusive_group(required=True)
    selection.add_argument("--plugin-zip", type=Path)
    selection.add_argument("--from-source", action="store_true")
    install.add_argument("--fingerprint-file", type=Path)
    install.add_argument("--publisher")
    install.add_argument("--archive-sha256")
    install.add_argument("--native-root", type=Path, default=os.getenv("OPA_WORKSWARM_ROOT") or None)
    install.add_argument("--workswarm-source", default="https://gitcode.com/openJiuwen/jiuwenswarm.git")
    for name in ("instance-home", "gateway-python", "worker-python"):
        install.add_argument("--" + name, type=Path)
    for name in ("dependencies-only", "reuse-hosts", "check-only"):
        install.add_argument("--" + name, action="store_true")
    install.add_argument("--personal-web", action=argparse.BooleanOptionalAction, default=True)
    install.add_argument("--with-tui", dest="skip_tui", action="store_false")
    install.add_argument("--skip-tui", action="store_true")
    for cmd in (release, install):
        cmd.add_argument("--wheelhouse", type=Path, default=os.getenv("OPA_WHEELHOUSE") or None)
        cmd.add_argument("--gateway-root", type=Path, default=os.getenv("OPA_GATEWAY_ROOT") or None)
        cmd.add_argument("--gateway-source", default=os.getenv("OPA_GATEWAY_SOURCE") or DEFAULT_SOURCE)
        cmd.add_argument("--oap-branch", action=argparse.BooleanOptionalAction)
    args = parser.parse_args()
    platform = getattr(args, "target_platform", None) or sysconfig.get_platform().replace("-", "_")
    if platform not in ("linux_x86_64", "linux_aarch64"):
        parser.error("Requires Linux x86_64 or aarch64")
    if args.command == "build":
        if args.from_source and not args.test_key:
            parser.error("--from-source requires --test-key")
        archive, _ = package(args, platform)
        print(archive)
        return
    if args.from_source and (args.fingerprint_file or args.publisher or args.archive_sha256):
        parser.error("Fingerprints require --plugin-zip")
    if args.plugin_zip and args.oap_branch is not None:
        parser.error("The signed ZIP determines the Gateway revision")
    if not args.reuse_hosts and (args.gateway_python or args.worker_python):
        parser.error("Interpreter paths require --reuse-hosts")
    check_platform(platform)
    setup(args, platform)


if __name__ == "__main__":
    main()
