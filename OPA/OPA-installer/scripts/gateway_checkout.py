"""Check the native Gateway without modifying its working tree."""
from pathlib import Path
import subprocess


def git(root, *args, env=None):
    result = subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True)
    if result.returncode:
        reason = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"Gateway {root}: git {args[0]} failed. {reason}")
    return result.stdout


def verify_gateway(root, gateway):
    root = Path(root).resolve()
    top, head = git(root, "rev-parse", "--show-toplevel", "HEAD").decode().splitlines()
    if (Path(top).resolve() != root or head != gateway["commit"]
            or git(root, "status", "--porcelain", "--untracked-files=all")):
        raise ValueError(f"Expected clean Gateway {gateway['commit']} at {root}, got {head}")
    if not (root / "agent_gateway/extensions/sdk/peer.py").is_file():
        raise ValueError(f"Missing Gateway Peer SDK at {root}")
