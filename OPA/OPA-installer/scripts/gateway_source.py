"""Resolve a service Gateway once, independently of Jiuwenswarm's SDK pin."""
import re
import subprocess


DEFAULT_SOURCE = "https://gitcode.com/openJiuwen/agent-gateway.git"


def branch_head(root, branch):
    result = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet",
                             "refs/remotes/origin/" + branch], capture_output=True, text=True)
    return result.stdout.strip() if not result.returncode else None


def branch_pin(gateway, commit):
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError(f"Invalid Gateway commit: {commit}")
    return dict(gateway, branch=gateway["oap_branch"], ref=gateway["oap_branch"],
                commit=commit, revision=commit[:9])


def resolve_gateway(gateway, source=DEFAULT_SOURCE, use_branch=None, root=None):
    if use_branch is None:
        use_branch = gateway.get("use_oap_branch", False)
    if not use_branch or "oap_branch" not in gateway:
        return gateway
    branch = gateway["oap_branch"]
    if root and root.exists():
        # An explicitly supplied checkout must work offline. Never update it in place.
        head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                                       text=True).strip()
        if head == gateway["commit"]:
            return gateway
        if head != branch_head(root, branch):
            raise ValueError(f"Expected origin/{branch} at {root}, got {head}")
    else:
        ref = "refs/heads/" + branch
        result = subprocess.check_output(["git", "ls-remote", "--exit-code", "--heads", "--", str(source), ref],
                                         text=True)
        head, found = result.split()
        if found != ref:
            raise ValueError(f"Expected {ref}, got {found}")
    return branch_pin(gateway, head)
