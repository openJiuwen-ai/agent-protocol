"""Validate the pinned OPA host pair before installing or starting local instances."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tomllib

from gateway_source import branch_head, branch_pin


MANIFEST = json.loads(Path(__file__).with_suffix(".json").read_text("utf-8"))
PAIRS = {pair["jiuwenswarm"]["version"]: pair for pair in [MANIFEST["current"], *MANIFEST["additional"]]}
SWARM_VERSION = os.environ.get("OPA_JIUWENSWARM_VERSION") or MANIFEST["current"]["jiuwenswarm"]["version"]
if SWARM_VERSION not in PAIRS:
    raise ValueError(f"Unsupported OPA_JIUWENSWARM_VERSION: {SWARM_VERSION}")


def source_pair(pair):
    """Use the exact service revision selected by the last successful source setup."""
    gateway = pair["gateway"]
    if "oap_branch" not in gateway or os.getenv("OPA_ACCEPTANCE_HOME"):
        return pair
    from opa_layout import host_home
    home = host_home()
    receipt = home / ".runtime" / f"gateway-{pair['jiuwenswarm']['version']}-{gateway['revision']}.commit"
    commit = os.getenv("OPA_SOURCE_GATEWAY_COMMIT")
    if not commit and receipt.is_file():
        commit = receipt.read_text("ascii").strip()
    if not commit or commit == gateway["commit"]:
        return pair
    return dict(pair, gateway=branch_pin(gateway, commit))


CURRENT = source_pair(PAIRS[SWARM_VERSION])
GATEWAY_REVISION = CURRENT["gateway"]["revision"]


def gateway_pair(head, root=None):
    if head == CURRENT["gateway"]["commit"]:
        return CURRENT
    for version, pair in PAIRS.items():
        gateway = pair["gateway"]
        if os.getenv("OPA_JIUWENSWARM_VERSION") and version != SWARM_VERSION:
            continue
        if head == gateway["commit"]:
            return pair
    # Standalone installer commands may run before setup has written a receipt.
    gateway = CURRENT["gateway"]
    if (root and gateway.get("use_oap_branch") and "branch" not in gateway
            and head == branch_head(root, gateway["oap_branch"])):
        return dict(CURRENT, gateway=branch_pin(gateway, head))
    return None


def check_host(name, root, pair=None):
    expected = (pair or CURRENT)[name]
    root = Path(root).resolve()
    git = ["git", "-C", str(root)]
    result = subprocess.run([*git, "rev-parse", "--show-toplevel", "HEAD"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise ValueError(f"Expected a {name} Git checkout at {root}")
    top, head = result.stdout.splitlines()
    if name == "gateway" and pair is None:
        pair = gateway_pair(head, root)
        if not pair:
            raise ValueError(f"{root}: expected a supported gateway commit, got {head}")
        expected = pair[name]
    if Path(top).resolve() != root or head != expected["commit"]:
        raise ValueError(f"{root}: expected {name} {expected['ref']} at {expected['commit']}, got {head}")
    if name == "gateway":
        if any((root / folder).exists() for folder in ("opa_extensions", "agent_gateway/opa_service")):
            raise ValueError("Expected an external-plugin Gateway")
        from gateway_checkout import verify_gateway
        verify_gateway(root, expected)
    if name == "jiuwenswarm" and subprocess.run([*git, "diff", "--quiet", "HEAD", "--"]).returncode:
        raise ValueError(f"Expected unmodified native Jiuwenswarm at {root}")
    return pair or CURRENT


def check_pair(gateway, native, pair=None):
    if pair is None and CURRENT["gateway"].get("use_oap_branch") and "branch" not in CURRENT["gateway"]:
        pair = check_host("gateway", gateway)
        if pair["jiuwenswarm"] != CURRENT["jiuwenswarm"]:
            raise ValueError(f"Expected Gateway for Jiuwenswarm {SWARM_VERSION}")
    else:
        pair = pair or CURRENT
        check_host("gateway", gateway, pair)
    check_host("jiuwenswarm", native, pair)
    with (Path(native) / "pyproject.toml").open("rb") as stream:
        metadata = tomllib.load(stream)
    name = "openjiuwen-agent-gateway"
    version = pair["gateway"]["version"]
    swarm = pair["jiuwenswarm"]
    if metadata["project"].get("version") != swarm.get("package_version", swarm["version"]):
        raise ValueError("Unexpected Jiuwenswarm version")
    if "worker_dependency" in pair["gateway"]:
        source = metadata.get("tool", {}).get("uv", {}).get("sources", {}).get(name, {})
        commit = pair["gateway"]["worker_dependency"]
        requirement = f"{name} @ git+{source.get('git')}@{commit}"
        if source.get("rev") != commit or requirement not in metadata["project"]["dependencies"]:
            raise ValueError(f"Jiuwenswarm must pin Gateway to {commit} in dependencies and uv sources")
    elif f"{name}=={version}" not in metadata["project"]["dependencies"]:
        raise ValueError("Native Jiuwenswarm must pin the paired Gateway release")
    with (Path(gateway) / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    if project["name"] != pair["gateway"].get("package", name) or project["version"] != version:
        raise ValueError("Unexpected Gateway package or version")
    return pair


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--native", type=Path, required=True)
    args = parser.parse_args()
    try:
        selected = check_pair(args.gateway, args.native)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(selected))
