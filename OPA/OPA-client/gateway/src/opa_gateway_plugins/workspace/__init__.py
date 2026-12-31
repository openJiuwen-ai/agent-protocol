"""Trusted bindings live outside all user projects. Manifests advertise, bindings authorize."""
from contextlib import contextmanager, ExitStack, closing
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
from uuid import uuid4

from opa_tool_common.collaboration.bindings import digest

from ..calendars import workspace_tool_enabled


def require(ok):
    if not ok:
        raise PermissionError("unavailable workspace resource")


def identity(principal):
    revision = getattr(principal, "user_revision", None) or getattr(principal, "revision", None)
    parts = [principal.org, principal.username, principal.agent, revision]
    require(all(isinstance(p, str) and p.strip() for p in parts))
    return digest(parts)


def home():
    value = os.getenv("OPA_WORKSPACE_HOME")
    if not value:
        return None
    path = Path(value)
    require(path.is_absolute() and path.resolve() == path and path != path.parent)
    return path


def _windows_root(root):
    # Reserve space for SQLite journal files on deep Windows instance paths.
    path = os.path.abspath(root)
    if path.startswith("\\\\?\\"):
        return Path(path)
    if path.startswith("\\\\"):
        path = "UNC\\" + path[2:]
    return Path("\\\\?\\" + path)


@contextmanager
def database(write=False):
    root = home()
    require(root and root.is_dir())
    file = root / "bindings.db"
    require(not file.is_symlink() and file.resolve() == file)
    if os.name != "nt":
        require(root.stat().st_uid == os.geteuid() and not root.stat().st_mode & 0o077)
    if file.exists():
        require(file.is_file() and file.stat().st_nlink == 1)
    else:
        require(write)
    db_path = _windows_root(root) / file.name if os.name == "nt" else file
    with closing(sqlite3.connect(db_path, timeout=3)) as db, db:
        if write:
            # A rolled-back first binding must still leave a readable empty
            # database, so the owner can preview and retry without restarting.
            db.execute("CREATE TABLE IF NOT EXISTS publication(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, revision INTEGER, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS decisions(id TEXT PRIMARY KEY, expires REAL, body TEXT)")
            db.execute("BEGIN IMMEDIATE")
        yield db


def file_bytes(path, limit=65536):
    path = Path(path)
    require(path.is_absolute() and ".." not in path.parts)
    with ExitStack() as stack:
        if os.name == "nt":
            # Pin the opened bytes. Reject junctions, symlinks and hard-linked files.
            for part in [*reversed(path.parents), path]:
                require(not part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            require(path.resolve(strict=True) == path)
            fd = os.open(path, os.O_RDONLY | os.O_BINARY)
            stack.callback(os.close, fd)
            require(os.path.samestat(os.fstat(fd), path.stat()) and path.resolve(strict=True) == path)
        else:
            fd = None
            for i, part in enumerate(path.parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if i != len(path.parts)-1:
                    flags |= os.O_DIRECTORY
                fd = os.open(part, flags, dir_fd=fd)
                stack.callback(os.close, fd)
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= limit)
        data = os.read(fd, limit+1)
        require(len(data) == st.st_size)
        return data


def relative(root, name):
    require(isinstance(name, str) and re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.[a-z]+", name))
    return root.joinpath(*PurePosixPath(name).parts)


def key(value):
    require(isinstance(value, str) and re.fullmatch("[a-z][a-z0-9_-]{0,47}", value))
    return value


def inspect_folder(root):
    """Use JSON subset of YAML. No includes, symlink aliases or code imports."""
    import yaml
    root = Path(root)
    require(root.is_absolute() and root == root.resolve(strict=True) and root.is_dir())
    require(root.parent != root and not root.name.startswith("."))
    storage = home()
    if storage:
        require(not root.is_relative_to(storage) and not storage.is_relative_to(root))
    pins = {}

    def load(rel):
        data = file_bytes(relative(root, rel))
        pins[rel] = sha256(data).hexdigest()
        return data.decode("utf-8")

    index = yaml.safe_load(load("workspace.yaml"))
    require(index.get("version") == 1 and set(index) <= {"version", "resources", "tools"})
    resources, tools = {}, {}
    for item in index.get("resources", []):
        name = key(item["id"])
        require(name not in resources and name != "catalog")
        require(item["kind"] in ("playbook", "material") and item["roles"])
        require(set(item["roles"]) <= {"owner", "secretary"})
        require(item["file"].startswith("playbooks/" if item["kind"] == "playbook" else "materials/"))
        require(item["file"].endswith(".md") and len(item["description"]) <= 240)
        require(len(load(item["file"]).encode()) <= 16384)
        if item["kind"] == "material":
            pins[item["file"]] = "live"
        resources[name] = item
    for item in index.get("tools", []):
        name = key(item["id"])
        desc = item["descriptor"]
        require(name not in tools and desc == f"tools/{name}/tool.yaml")
        tool = yaml.safe_load(load(desc))
        require(tool["id"] == name and tool["entry"] == f"tools/{name}/main.js")
        load(tool["entry"])
        for label, spec in tool["operations"].items():
            key(label)
            effect = spec["effect"]
            roles = {"read": {"owner", "secretary"}, "write": {"owner"}, "grant": {"secretary"},
                     "redeem": {"secretary"}, "view": {"view"}}[effect]
            require(spec["roles"] and set(spec["roles"]) <= roles)
            if effect in ("write", "grant"):
                require(isinstance(spec["prompt"], str) and 0 < len(spec["prompt"]) <= 240)
            if effect == "grant":
                require(spec["key"] in spec["params"]["required"])
                require(tool["operations"][spec["redeem"]]["effect"] == "redeem")
            require(spec["params"].get("additionalProperties") is False)
            require(len(json.dumps(spec["params"])) < 8192 and "$ref" not in json.dumps(spec["params"]))
        tools[name] = tool
    require(resources or tools)
    require("workspace.yaml" in pins)
    return dict(root=str(root), pins=pins, resources=resources, tools=tools)


def publish(principal, root, *, card=None, visitors=(), expected=None, initial=False, policy_ref=None,
            activate=None):
    plan = inspect_folder(root)
    require(expected and digest(plan) == expected)
    require(bool(card) == bool(visitors) and all(
        re.fullmatch(r"[a-z0-9.-]+/[a-z0-9-]+@[a-z0-9.-]+", v) for v in visitors))
    if card:
        require(isinstance(card, str) and card.strip())
    require(home() is not None)
    home().mkdir(parents=True, mode=0o700, exist_ok=True)
    plan.update(version=uuid4().hex, card=card, visitors=list(visitors))
    if policy_ref is not None:
        require(initial and card and isinstance(policy_ref, str) and policy_ref)
        plan["policy_ref"] = policy_ref
    if activate is not None:
        require(initial and policy_ref)
        plan["scope_policy"] = True
    # The activation context outlives the transaction so a failed SQLite commit
    # also restores the old in-memory policy. Never yield to the event loop here.
    with ExitStack() as stack, database(True) as db:
        if initial:
            require(binding(principal, db) is None)
        db.execute("INSERT OR REPLACE INTO publication VALUES (?,?)", (identity(principal), json.dumps(plan)))
        if activate is not None:
            stack.enter_context(activate(plan["version"]))
    return plan["version"]


def binding(principal, db=None):
    if not home() or not (home() / "bindings.db").exists():
        return None
    if db is None:
        with database() as db:
            return binding(principal, db)
    row = db.execute("SELECT body FROM publication WHERE id=?", (identity(principal),)).fetchone()
    return json.loads(row[0]) if row else None


def pinned(plan, file):
    data = file_bytes(relative(Path(plan["root"]), file))
    require(plan["pins"][file] in ("live", sha256(data).hexdigest()))
    return data.decode("utf-8")


def catalog(plan, agent, role):
    result = dict(account=agent, version=plan["version"], resources={}, tools={})
    for name, item in plan["resources"].items():
        if role in item["roles"]:
            result["resources"][name] = {k: item[k] for k in ("kind", "description")}
    for name, tool in plan["tools"].items():
        if not workspace_tool_enabled(tool):
            continue
        ops = {k: v for k, v in tool["operations"].items() if role in v["roles"]}
        if ops:
            result["tools"][name] = dict(operations=ops)
    require(len(json.dumps(result).encode()) <= 32768)
    return result


def attach(options, principal, turn=None, sender=None):
    plan = binding(principal)
    if not plan:
        return options
    if turn and (turn.origin != "owner" or plan["card"] != turn.card_name or sender not in plan["visitors"]
                 or options.get("sender_card") is not None):
        return options
    if turn:
        root = Path(plan["root"])
        state = Path(options["root"]).parent.resolve()
        require(not root.is_relative_to(state) and not state.is_relative_to(root))
    view = catalog(plan, principal.agent, "secretary" if turn else "owner")
    if view["resources"] or view["tools"]:
        options["catalog"] = view
        options["tools"] = sorted(set(options["tools"]) | {"workspace_read"} |
                                  ({"workspace_tool"} if view["tools"] else set()))
    return options


def summary(view):
    return dict(resources=view["resources"], tools={k: list(v["operations"]) for k, v in view["tools"].items()})


def state_key(principal, plan, tool):
    return digest(identity(principal), plan["root"], tool)


def state(db, name):
    row = db.execute("SELECT revision, body FROM records WHERE id=?", (name,)).fetchone()
    return (row[0], json.loads(row[1])) if row else (0, {})
