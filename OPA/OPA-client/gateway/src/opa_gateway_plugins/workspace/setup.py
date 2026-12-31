"""First publication for an authenticated personal Web profile.

Only the launcher supplies filesystem roots. Nothing in a model turn or a Web
request can name a local path. A preview grants no rights.
"""
import asyncio
from hashlib import sha256
from pathlib import Path
import re
import shutil
from tempfile import mkdtemp

from . import (binding, digest, file_bytes, home, identity, inspect_folder, publish,
               relative, require, workspace_tool_enabled)
from .policy_file import permissions


def _private(settings, principal):
    return Path(settings["folders"]) / identity(principal)


def choices(settings, principal):
    """Discover public templates and this principal's own optional prepared inputs."""
    roots = [(Path(settings["examples"]), "*/*/workspace/workspace.yaml", "")]
    roots.append((_private(settings, principal) / "inputs", "*/workspace/workspace.yaml", "个人/"))
    options = {}
    for base, pattern, prefix in roots:
        if not base.is_dir() or base.resolve() != base:
            continue
        for manifest in sorted(base.glob(pattern)):
            role = manifest.parent.parent
            names = role.relative_to(base).parts
            if (manifest.resolve() == manifest and manifest.is_file()
                    and all(re.fullmatch(r"[\w-]{1,80}", name) for name in names)):
                options[prefix + "/".join(names)] = role
    return options


def local_copy(settings, principal, plan):
    role = Path(plan["root"]).parent
    return role.parent == _private(settings, principal) and role.name.startswith("bound-")


def bound_policy(settings, principal):
    plan = binding(principal)
    if not plan or not plan.get("policy_ref"):
        return None
    role = Path(plan["root"]).parent
    policy = role / "policy.yaml"
    require(role.parent == _private(settings, principal) and policy.resolve(strict=True) == policy)
    # Publications made before live activation used the YAML revision alone.
    return policy, {plan["card"]: plan["policy_ref"]}, plan["version"] if plan.get("scope_policy") else None


def preview(settings, principal, cards, epoch, params):
    require(set(params) == {"choice", "card", "policy"})
    role = choices(settings, principal)[params["choice"]]
    plan = inspect_folder(role / "workspace")
    if plan["tools"]:
        from .runner import run
        require(run("function invoke(x){return x}", {"ready": True}) == {"ready": True})
    summary, visitors = permissions(principal, cards, params["card"], params["policy"])
    ref = summary["profile"] if summary else None
    # Materials are live after publication. Pin even those bytes for the initial copy.
    files = {name: file_bytes(relative(role / "workspace", name)) for name in plan["pins"]}
    pins = {name: sha256(data).hexdigest() for name, data in files.items()}
    require(all(pin in ("live", pins[name]) for name, pin in plan["pins"].items()))
    operations, disabled = {}, []
    roles = {"owner", "view"} | ({"secretary"} if ref else set())
    for name, tool in plan["tools"].items():
        if not workspace_tool_enabled(tool):
            disabled.append(name)
            continue
        operations[name] = [f"{op} ({spec['effect']})" for op, spec in tool["operations"].items()
                            if roles.intersection(spec["roles"])]
    approval = digest(identity(principal), epoch, params, plan, pins, summary, visitors)
    view = dict(approval=approval, resources={k: v["roles"] for k, v in plan["resources"].items()}, tools=operations,
                disabled=disabled, policy=summary, visitors=visitors, source=plan["root"], card=params["card"])
    return view, files, params["policy"], plan


def _install(settings, principal, config, snapshot, activate):
    from ..collaboration.policy import Policies
    view, files, text, plan = snapshot
    ref = view["policy"]["profile"] if view["policy"] else None
    base = _private(settings, principal)
    require(base.resolve() == base and not base.is_relative_to(home()) and not home().is_relative_to(base))
    base.mkdir(parents=True, mode=0o700, exist_ok=True)
    role = Path(mkdtemp(prefix="bound-", dir=base))
    root = role / "workspace"
    try:
        for name, data in files.items():
            path = relative(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as out:
                out.write(data)
        enable = None
        if ref:
            policy = role / "policy.yaml"
            policy.write_bytes(text.encode("utf8"))
            refs = {principal.agent: {view["card"]: ref}}
            candidate = Policies(dict(config, policy_refs=refs, disclosure_policy_ref=str(policy)), policy)

            def enable(version):
                return activate(candidate, view["card"], version)

        publish(principal, root, card=view["card"] or None, visitors=view["visitors"],
                expected=digest(dict(plan, root=str(root))), initial=True, policy_ref=ref, activate=enable)
    except BaseException:
        shutil.rmtree(role, ignore_errors=True)
        raise
    return dict(bound=True, relogin=False, policyConfigured=bool(ref), folder=str(root))


async def handle(settings, principal, cards, config, epoch, params, active, activate):
    require(home() and not binding(principal) and not config["policy_refs"].get(principal.agent))
    if params == {"action": "list"}:
        return dict(choices=list(choices(settings, principal)), inputs=str(_private(settings, principal) / "inputs"))
    action, fields = params["action"], dict(params)
    del fields["action"]
    require(action in ("preview", "bind"))
    approved = fields.pop("approval", None)
    snapshot = await asyncio.to_thread(preview, settings, principal, cards, epoch, fields)
    require(active() and not binding(principal) and not config["policy_refs"].get(principal.agent))
    if action == "preview":
        return snapshot[0]
    require(approved == snapshot[0]["approval"])
    return _install(settings, principal, config, snapshot, activate)
