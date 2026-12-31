"""Provision an isolated Gateway from a pinned revision, without modifying its source repository."""
import argparse
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway_checkout import git, verify_gateway
from gateway_source import DEFAULT_SOURCE, branch_pin, resolve_gateway
from host_versions import PAIRS, SWARM_VERSION


def prepare(root, source, gateway):
    root = root.resolve()
    if not root.exists():
        root.parent.mkdir(parents=True, exist_ok=True)
        branch = ["--depth", "1", "--single-branch", "--branch", gateway["branch"]] if gateway.get("branch") else []
        subprocess.run(["git", "clone", "--no-checkout", "--no-hardlinks", "-c", "core.longpaths=true",
                        *branch, "--", source, str(root)], check=True)
        # A signed ZIP may predate the current branch tip.
        if branch and git(root, "rev-parse", "HEAD").decode().strip() != gateway["commit"]:
            git(root, "fetch", "--depth", "1", "origin", gateway["commit"])
        git(root, "checkout", "--detach", gateway["commit"])
    verify_gateway(root, gateway)
    print(f"Gateway {gateway['commit']} at {root}: verified {gateway['branch']}")


def prepare_worker(root, source, commit, verify_only=False):
    """The Worker imports its own unpatched SDK for the native plugin API."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from lifecycle import worker_gateway
    root = root.resolve()
    if not root.exists() and not verify_only:
        root.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--no-checkout", "--no-hardlinks", "-c", "core.longpaths=true",
                        "--", source, str(root)], check=True)
        git(root, "checkout", "--detach", commit)
    print("Verified Worker SDK", worker_gateway(root, commit))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--source", default=DEFAULT_SOURCE)
    parser.add_argument("--oap-branch", action=argparse.BooleanOptionalAction)
    parser.add_argument("--target", help="Require the target pinned by the ZIP")
    parser.add_argument("--worker-sdk", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    try:
        gateway = PAIRS[SWARM_VERSION]["gateway"]
        if args.worker_sdk:
            if "worker_dependency" not in gateway:
                parser.error("No pinned SDK for this Worker")
            prepare_worker(args.gateway, args.source, gateway["worker_dependency"], args.verify_only)
        else:
            if not args.target:
                gateway = resolve_gateway(gateway, args.source, args.oap_branch, args.gateway)
            elif args.oap_branch and "oap_branch" in gateway:
                gateway = branch_pin(gateway, args.target)
            elif args.target != gateway["commit"]:
                parser.error("Gateway target differs from the pinned revision")
            if args.verify_only:
                verify_gateway(args.gateway, gateway)
            else:
                prepare(args.gateway, args.source, gateway)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
