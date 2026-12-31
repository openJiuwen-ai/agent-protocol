"""Deny-by-default Skill command permissions for authenticated callers."""
import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from .skill_package import check_skill


def unique_fields(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError("Duplicate field")
        obj[name] = value
    return obj


def read_object(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 262144:
        raise ValueError("Invalid configuration")
    data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


@dataclass(frozen=True)
class SecretaryPolicy:
    path: Path
    organization: str
    owner: str
    skill: Path

    @classmethod
    def from_environment(cls):
        path = os.getenv("OPA_SECRETARY_PERMISSIONS")
        if path:
            return cls(Path(path), os.environ["OPA_TEST_ORG"], os.environ["OPA_SECRETARY_OWNER"],
                       Path(os.environ["OPA_SECRETARY_SKILL_DIR"]))

    def scope(self, role, requester):
        policy = read_object(self.path)
        if (policy.get("default") != "deny" or not self.organization or policy["organization"] != self.organization
                or not requester or not self.owner or self.skill.is_symlink()):
            raise PermissionError("Invalid Skill policy")
        workspace = self.path.parent / policy["workspaces"][self.owner]
        if not workspace.is_dir() or workspace.is_symlink():
            raise PermissionError("Invalid Skill workspace")
        matches = [g for g in policy["grants"] if (g["role"], g["owner"], g["requester"], g["skill"]) ==
                   (role, self.owner, requester, self.skill.name)]
        if len(matches) != 1:
            raise PermissionError("Missing or ambiguous Skill grant")
        return workspace.resolve(), matches[0], policy["revision"]

    def command_guide(self, role, requester):
        _, _, revision = self.scope(role, requester)
        files = check_skill(self.skill, revision)
        return files.get(Path("references/commands.md"), b"").decode("utf-8")

    def authorize(self, role, requester, call):
        workspace, grant, revision = self.scope(role, requester)
        if (call.keys() != {"skill", "script", "subcommand", "args"} or call["skill"] != self.skill.name
                or not isinstance(call["args"], dict)):
            raise PermissionError("Invalid Skill call")
        rules = [c for c in grant["commands"] if (c["script"], c["subcommand"]) ==
                 (call["script"], call["subcommand"])]
        if len(rules) != 1 or not call["args"].keys() <= set(rules[0]["allowed_args"]):
            raise PermissionError("Command or arguments outside the grant")
        rule = rules[0]
        if rule["access"] not in {"read", "confirm", "delegated"}:
            raise PermissionError("Invalid access mode")
        return workspace, rule, revision

    async def execute(self, scope, call, context):
        """Execute the reviewed bytes in a clean interpreter. Never interpolate model input into argv."""
        workspace, rule, revision = scope
        content = check_skill(self.skill, revision)
        entry = Path("scripts") / rule["script"]
        if entry not in content or entry.parent != Path("scripts") or entry.suffix != ".py":
            raise PermissionError("Invalid script")
        request = dict(context, command=call["subcommand"], args=call["args"], limits=rule.get("limits", {}))
        payload = json.dumps(request, allow_nan=False).encode()
        if len(payload) > 65536:
            raise ValueError("Skill input too large")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for path, data in content.items():
                if path.parent == entry.parent:
                    (root / path.name).write_bytes(data)
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-E", "-s", "-S", "-X", "utf8", str(root / entry.name),
                cwd=workspace, env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(payload), 12)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        if proc.returncode or len(stdout) > 65536:
            raise RuntimeError("Skill command failed")
        result = json.loads(stdout, object_pairs_hook=unique_fields)
        if not isinstance(result, dict):
            raise ValueError("Invalid Skill result")
        return result
