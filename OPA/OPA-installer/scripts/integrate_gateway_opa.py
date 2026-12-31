# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate a native Gateway checkout."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_versions


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=False,
    )


def report(status: str, code: int, **details: object) -> int:
    print(json.dumps({"status": status, **details}, ensure_ascii=True))
    return code


def integrate(args: argparse.Namespace) -> int:
    root = args.gateway.resolve()
    context = {"gateway": str(root)}
    if not root.is_dir():
        return report("invalid_target", 2, **context, detail="Gateway directory does not exist.")

    repo = git(root, "rev-parse", "--show-toplevel", "HEAD")
    if repo.returncode:
        return report(
            "invalid_target", 2, **context,
            detail=repo.stderr.decode("utf-8", errors="replace").strip(),
        )
    top, head = repo.stdout.decode("utf-8").splitlines()
    if Path(top).resolve() != root or not (root / "agent_gateway").is_dir():
        return report("invalid_target", 2, **context, detail="Pass the root of the Agent Gateway checkout.")
    context["head"] = head
    pair = host_versions.gateway_pair(head, root)
    if not pair:
        return report("incompatible_gateway", 3, **context, detail=f"Expected Gateway from host_versions.json, got {head}.")
    try:
        host_versions.check_host("gateway", root)
    except ValueError as error:
        return report("invalid_target", 2, **context, detail=str(error))
    return report("external_only", 0, **context, installed=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True, help="Root of the target Gateway checkout.")
    parser.add_argument("--check", action="store_true", help="Verify the native checkout (default).")
    args = parser.parse_args()
    try:
        return integrate(args)
    except (OSError, UnicodeError) as error:
        return report("environment_error", 2, detail=str(error))


if __name__ == "__main__":
    raise SystemExit(main())
