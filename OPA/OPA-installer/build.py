"""Build an offline OPA bundle from tracked sources, never from editable packages."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
from gateway_source import DEFAULT_SOURCE, resolve_gateway

import opa_layout as layout

ROOT = layout.ROOT
PROJECTS = [p.relative_to(ROOT).as_posix() for p in layout.PROJECTS]
CA = layout.PATHS["ca"].relative_to(ROOT).as_posix()
EXAMPLES = layout.PATHS["examples"].relative_to(ROOT)
TEMPLATES = ("budget-qa/alice", "budget-qa/bob", "meeting/alice", "meeting/bob", "meeting/carol")
PAIR = json.loads((HERE / "scripts/host_versions.json").read_bytes())["current"]
SWARM = PAIR["jiuwenswarm"]["commit"]


def encoded(obj):
    return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def dependency_pins(target):
    pins = json.loads((HERE / "dependencies.json").read_bytes())
    if target == "win_amd64":
        return pins
    portable = {name: digest for name, digest in pins.items() if name.endswith("-none-any.whl")}
    return portable | json.loads((HERE / "linux-wheels.json").read_bytes())[target]


def collect(tmp, revision, dependencies, target_platform="win_amd64"):
    paths = [f"{p}/{suffix}" for p in PROJECTS for suffix in ("src", "pyproject.toml")]
    if revision is None:
        # Local test archive only. Copy importable sources, never compile on developer hosts.
        names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *paths, CA)
        for name in names.decode().split("\0"):
            if not name or Path(name).suffix not in {".py", ".js", ".html", ".css", ".json", ".md", ".yaml", ".crt"}:
                continue
            src = ROOT / name
            if not src.exists():
                continue
            if src.is_symlink() or not src.resolve().is_relative_to(ROOT):
                raise ValueError(name)
            dest = tmp / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src.read_bytes())
    else:
        with ZipFile(BytesIO(git("archive", "--format=zip", revision, *paths, CA))) as sources:
            sources.extractall(tmp)
    files = {"config/trust/opa-ioa-ca.crt": (tmp / CA).read_bytes()}
    # Ship only committed template workspaces, never local inputs or adjacent account policies.
    templates = [(EXAMPLES / name / "workspace").as_posix() for name in TEMPLATES]
    with ZipFile(BytesIO(git("archive", "--format=zip", revision or "HEAD", *templates))) as archive:
        for entry in archive.infolist():
            if not entry.is_dir():
                files["config/examples/" + Path(entry.filename).relative_to(EXAMPLES).as_posix()] = archive.read(entry)
    if revision is None:
        for project in PROJECTS:
            base = tmp / project / "src"
            for path in base.rglob("*"):
                if path.is_file():
                    files["python/sources/" + path.relative_to(base).as_posix()] = path.read_bytes()
    else:
        wheels = tmp / "wheels"
        wheels.mkdir()
        for project in PROJECTS:
            subprocess.run([sys.executable, "-I", "-B", "-c",
                            "import setuptools.build_meta as b, sys; b.build_wheel(sys.argv[1])",
                            str(wheels)], cwd=tmp / project, check=True, stdout=subprocess.DEVNULL)
        if len(list(wheels.glob("*.whl"))) != len(PROJECTS):
            raise ValueError(f"Expected {len(PROJECTS)} OPA wheels")
        for wheel in wheels.glob("*.whl"):
            if not wheel.name.endswith("-py3-none-any.whl"):
                raise ValueError(wheel.name)
            files["python/wheels/" + wheel.name] = wheel.read_bytes()
    for name, digest in dependency_pins(target_platform).items():
        data = (dependencies / name).read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"Wrong offline wheel: {name}")
        files["python/dependencies/" + name] = data
    for role in ("gateway", "worker"):
        required = []
        for name in files:
            if name.startswith("python/dependencies/"):
                if role == "gateway" or not name.startswith(("python/dependencies/rfc8785-", "python/dependencies/quickjs_ng-")):
                    required.append(name)
            elif name.startswith("python/wheels/"):
                worker = "/openjiuwen_opa_tool-" in name
                common = "/openjiuwen_opa_tool_common-" in name
                if common or worker == (role == "worker"):
                    required.append(name)
        files[f"python/{role}.lock"] = encoded(sorted(required))
    src = tmp / layout.GATEWAY.relative_to(ROOT) / "src/opa_gateway_plugins"
    for directory, target, manifest in [
        ("gateway_app", "applications/opa", "extension.yaml"),
        ("gateway_opa", "applications/opa_protocol", "extension.yaml"),
        ("gateway_v2", "packages/gateway.opa/0.1.0", "manifest.json"),
    ]:
        for name in ("extension.py", manifest):
            files[f"gateway/{target}/{name}"] = (src / directory / name).read_bytes()
    for name in ("index.html", "session.css", "session.js"):
        files["web/opa_ui/frontend/dist/" + name] = (src / "owner_ui" / name).read_bytes()
    files["web/opa_ui/extension.yaml"] = (src / "owner_ui/extension.yaml").read_bytes()
    files["web/owner_panel.js"] = (src / "owner_panel.js").read_bytes()
    files["web/owner-bridge.js"] = (src / "owner_ui/owner-bridge.js").read_bytes()
    files["web/extension.py"] = (src / "web_owner_extension.py").read_bytes()
    tool = tmp / layout.WORKER.relative_to(ROOT) / "src"
    # Materialize the exact same role declarations used by the native installer.
    subprocess.run([sys.executable, "-I", "-B", "-c", """
import sys
from pathlib import Path
sys.path[:0] = sys.argv[1:]
from opa_tool.install_owner import plugin_files
for role in ("owner", "secretary"):
    dest = Path("worker/plugins/opa-collaboration-" + role)
    dest.mkdir(parents=True)
    for name, data in plugin_files(role).items():
        (dest / name).write_bytes(data)
""", str(tool), str(tmp / layout.COMMON.relative_to(ROOT) / "src")], cwd=tmp, check=True)
    for path in (tmp / "worker/plugins").glob("*/*"):
        files[path.relative_to(tmp).as_posix()] = path.read_bytes()
    skills = tool / "opa_tool/skills"
    for path in skills.rglob("SKILL.md"):
        name = "-".join(reversed(path.parent.relative_to(skills).parts))
        text = path.read_text("utf8").replace(f"name: {path.parent.name}\n", f"name: {name}\n", 1)
        files[f"worker/skills/{name}/SKILL.md"] = text.encode()
    files["config/relay.json"] = encoded({"organization": "opa-ioa.com",
        "organization_center_url": "https://opa-ioa.com:9000/opa/v1/center",
        "relay_url": "wss://opa-ioa.com:9001/opa/v1/relay"})
    files["config/direct.example.json"] = encoded({
        "owner": "opa", "trust_domain": "opa-ioa.com", "identity": "opa-session",
        "presence": "opa-registry", "key_resolver": "opa-registry", "signer": "ed25519-local",
        "verifier": "ed25519", "protocol": {"id": "opa", "wire": "legacy-frame-v3"},
        "resolver": {"id": "opa-with-node-map", "map": {"<remote-agent>": "gateway-bob"}},
        "link_auth": {"id": "mtls", "ca_file": "<CA>", "cert_file": "<cert>", "key_file": "<key>"},
        "driver": {"id": "direct-ws", "role": "connect", "node": "gateway-alice",
                   "peers": {"gateway-bob": {"url": "wss://localhost:19080/peer", "sha256": "<pin>"}}}})
    return files


def build(output, dependencies, key, revision="HEAD", *, oap_branch=None, gateway_source=DEFAULT_SOURCE,
          gateway_root=None, target_platform="win_amd64"):
    gateway = resolve_gateway(PAIR["gateway"], gateway_source, oap_branch, gateway_root)
    if revision is not None:
        revision = git("rev-parse", "--verify", revision + "^{commit}").decode().strip()
    with TemporaryDirectory(prefix="opa-build-") as tmp:
        files = collect(Path(tmp), revision, dependencies, target_platform)
    for name in ("install.py", "install.ps1", "launch.py", "lifecycle.py", "verify.py", "existing.py", "bootstrap.py", "README.md"):
        files[name] = (HERE / name).read_bytes()
    files["scripts/gateway_checkout.py"] = (HERE / "scripts/gateway_checkout.py").read_bytes()
    selection = {"gateway_branch": gateway["branch"]}
    files["plugin.yaml"] = encoded(dict(schema_version=1, id="opa", version="0.1.0", source=revision or "local-test-sources",
        gateway=gateway["commit"], **selection, jiuwenswarm=SWARM, platform=target_platform, python="3.12",
        worker_dependency=PAIR["gateway"]["worker_dependency"],
        worker_gateway=PAIR["gateway"]["worker_dependency"],
        managed_launch=1, profiles=["relay", "direct"], targets=["gateway", "worker", "all"]))
    files["checksums.sha256"] = encoded({k: sha256(v).hexdigest() for k, v in files.items()})
    files["signature"] = key.sign(files["checksums.sha256"])
    files["public.key"] = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    with ZipFile(output, "x", ZIP_DEFLATED) as archive:
        for name in sorted(files):
            archive.writestr(name, files[name])
    return {"Publisher": sha256(files["public.key"]).hexdigest(),
            "ArchiveSha256": sha256(output.read_bytes()).hexdigest()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-platform", choices=("win_amd64", "linux_x86_64", "linux_aarch64"), default="win_amd64")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--dependencies", required=True, type=Path)
    parser.add_argument("--oap-branch", action=argparse.BooleanOptionalAction,
                        help="Resolve the latest feature/OAP commit instead of the fixed service revision")
    parser.add_argument("--gateway-source", default=DEFAULT_SOURCE)
    parser.add_argument("--gateway-root", type=Path, help="Reuse an existing local Gateway checkout")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--key", type=Path, help="Private Ed25519 seed (32 bytes) outside the repo")
    choice.add_argument("--test-key", action="store_true", help="Ephemeral key for local validation")
    parser.add_argument("--test-sources", action="store_true", help="Copy working tree sources without building wheels")
    parser.add_argument("--json", action="store_true", help="Print the two verification fingerprints as JSON")
    args = parser.parse_args()
    if args.test_sources and not args.test_key:
        parser.error("--test-sources requires --test-key")
    signing = (Ed25519PrivateKey.from_private_bytes(args.key.read_bytes())
               if args.key else Ed25519PrivateKey.generate())
    result = build(args.output, args.dependencies, signing, None if args.test_sources else "HEAD",
                   oap_branch=args.oap_branch, gateway_source=args.gateway_source, gateway_root=args.gateway_root, target_platform=args.target_platform)
    if args.json:
        print(json.dumps(result))
    else:
        print("Public key SHA256", result["Publisher"])
        print("Archive SHA256", result["ArchiveSha256"])
