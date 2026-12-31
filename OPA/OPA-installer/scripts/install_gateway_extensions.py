"""Stage OPA application, package and optional Peer SDK protocol outside Gateway."""
import argparse
import ast
from pathlib import Path
import shutil
import tempfile

from host_versions import check_host
from opa_layout import GATEWAY


def stage(gateway: Path, destination: Path, *, with_peer=False):
    gateway, destination = gateway.resolve(), destination.resolve()
    if with_peer:
        sdk = gateway / "agent_gateway/extensions/sdk/peer.py"
        if not sdk.is_file():
            raise ValueError("Gateway peer SDK source missing")
        classes = {node.name for node in ast.parse(sdk.read_text(encoding="utf-8")).body
                   if isinstance(node, ast.ClassDef)}
        if not {"PeerProvider", "PeerPort"} <= classes:
            raise ValueError("Expected Gateway peer SDK source checkout")
    else:
        check_host("gateway", gateway)
    if destination.is_relative_to(gateway):
        raise ValueError("Choose an extension directory outside the Gateway checkout")
    source = GATEWAY / "src/opa_gateway_plugins"
    packages = {"applications/opa": ("gateway_app", "extension.yaml"),
                "packages/gateway.opa/0.1.0": ("gateway_v2", "manifest.json")}
    if with_peer:
        packages["applications/opa_protocol"] = ("gateway_opa", "extension.yaml")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"Select a new staging directory: {destination}")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        root = Path(tmp) / "opa"
        for prefix, (folder, manifest) in packages.items():
            target = root / prefix
            target.mkdir(parents=True)
            for filename in ("extension.py", manifest):
                shutil.copyfile(source / folder / filename, target / filename)
        root.rename(destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--with-peer", action="store_true")
    args = parser.parse_args()
    try:
        root = stage(args.gateway, args.destination, with_peer=args.with_peer)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"extensions.extension_dirs = {(root / 'applications').as_posix()}")
    print(f"extensions.install_dir = {(root / 'packages').as_posix()}")
