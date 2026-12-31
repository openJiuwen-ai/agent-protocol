"""Bounded text operations under a per-reception root or an explicitly granted share."""
from contextlib import contextmanager
from difflib import SequenceMatcher
import os
from pathlib import Path, PurePosixPath
import secrets
import stat
import unicodedata

from opa_tool_common.collaboration.bindings import digest
from ...workspace.approval import approval_timeout

OPERATIONS = ("read", "write", "delete", "move")


def validate_resources(resources, *, state=None, policy=None):
    if not isinstance(resources, dict):
        raise ValueError("invalid resources")
    if "calendar_accept_timeout_seconds" in resources:
        raise ValueError("replace calendar_accept_timeout_seconds with workspace_timeout_seconds")
    approval_timeout(resources)
    roots = []
    shares = resources.get("shares", {})
    if not isinstance(shares, dict):
        raise ValueError("invalid share mapping")
    for alias, share in shares.items():
        if (not isinstance(alias, str) or not alias.isidentifier() or not isinstance(share, dict)
                or set(share) - {"root", "deny", *OPERATIONS} or not isinstance(share.get("root"), str)):
            raise ValueError("invalid share")
        root = Path(share["root"])
        if (not root.is_absolute() or root == Path(root.anchor)
                or any(p.startswith(".") for p in root.parts)):
            raise ValueError("invalid share directory")
        if any(root.is_relative_to(old) or old.is_relative_to(root) for old in roots):
            raise ValueError("overlapping shares")
        if state and (root.is_relative_to(state) or state.is_relative_to(root)):
            raise ValueError("state directory cannot be shared")
        if policy and policy.is_relative_to(root):
            raise ValueError("policy cannot be shared")
        roots.append(root)
    for rules in (resources, *shares.values()):
        for key in (*OPERATIONS, "deny"):
            paths = rules.get(key, [])
            if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
                raise ValueError("invalid path policy")


def _canonical(path):
    return unicodedata.normalize("NFC", path).casefold().rstrip("/")


def _permitted(rules, operation, path):
    rel = PurePosixPath(path)
    key = _canonical(path)
    denied = (_canonical(p) for p in rules.get("deny", ()))
    if (not rel.parts or rel.is_absolute() or any(p.startswith(".") for p in rel.parts)
            or path != rel.as_posix() or "\\" in path or ":" in path or "\0" in path
            or path not in rules.get(operation, ())
            or any(key == p or key.startswith(p + "/") for p in denied)):
        raise PermissionError("resource outside policy")
    return rel.parts


def command_paths(resources):
    """Restrict the Agent-side reviewer to already granted paths, without sending file content."""
    paths = []
    for path in resources.get("read", ()):
        try:
            _permitted(resources, "read", path)
        except PermissionError:
            continue
        paths.append(digest(path))
    return paths


def path_rule(ctx, name, args):
    resources = ctx.options["resources"]
    root = Path(ctx.options["root"])
    rules = resources
    operation = "read"
    if name == "secretary_external":
        rules = resources.get("shares", {}).get(args["share"])
        if not rules:
            raise PermissionError("unavailable share")
        share = Path(rules["root"])
        # The host state tree, other receptions and symlink aliases are not shares.
        if (not share.is_absolute() or share != share.resolve(strict=True)
                or share.is_relative_to(root.parent) or root.parent.is_relative_to(share)):
            raise PermissionError("private or aliased share")
        root = share
        operation = args["action"]
    elif name == "secretary_write":
        operation = args.get("action", "write")
    elif name == "secretary_command" and args["command"] not in resources.get("commands", []):
        raise PermissionError("command not authorized")
    parts = _permitted(rules, operation, args["path"])
    dest = _permitted(rules, "write", args["destination"]) if operation == "move" else None
    return root, operation, parts, dest


@contextmanager
def directory(root, parts):
    # Pin each component, including the configured root. Never fall back to open(path).
    if not root.is_absolute() or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise PermissionError("secure directory handles unavailable")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root.anchor, flags)
    try:
        for part in (*root.parts[1:], *parts[:-1]):
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read(fd, name, limit):
    file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(file, "rb") as stream:
        attrs = os.fstat(file)
        if not stat.S_ISREG(attrs.st_mode) or attrs.st_nlink != 1 or attrs.st_size > limit:
            raise PermissionError("file type or size not allowed")
        content = stream.read(limit + 1)
        if len(content) > limit:
            raise PermissionError("oversized file")
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PermissionError("not a text resource") from exc


def line_delta(before, after):
    rows = SequenceMatcher(None, before.splitlines(keepends=True), after.splitlines(keepends=True))
    return sum(max(b-a, d-c) for op, a, b, c, d in rows.get_opcodes() if op != "equal")


class Workspace:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS changes(sid TEXT, path TEXT, lines INTEGER, "
                       "PRIMARY KEY(sid,path))")

    def charge(self, ctx, args, delta):
        # Charge each mutation, including reversions and changes in a shared directory.
        with self.store.transaction() as db:
            total = db.execute("SELECT COALESCE(SUM(lines),0) FROM changes WHERE sid=?", (ctx.sid,)).fetchone()[0]
            if total + delta > ctx.options["resources"].get("max_changed_lines", 0):
                raise PermissionError("change budget exceeded")
            db.execute("INSERT INTO changes VALUES (?,?,?) ON CONFLICT(sid,path) DO UPDATE SET "
                       "lines=lines+excluded.lines", (ctx.sid, digest(args.get("share"), args["path"]), delta))

    async def run(self, ctx, name, args, verify):
        verify()
        root, operation, parts, dest = path_rule(ctx, name, args)
        limit = min(ctx.options["resources"].get("max_bytes", 65536), 65536)
        if limit < 1:
            raise PermissionError("invalid byte limit")
        with directory(root, parts) as fd:
            try:
                text = read(fd, parts[-1], limit)
            except FileNotFoundError:
                if operation != "write":
                    raise
                text = ""
            if name == "secretary_command":
                # These built-ins consume bounded text, never a shell command or a file path.
                command = args["command"]
                if command == "line_count":
                    return {"count": text.count("\n")}
                if command == "word_count":
                    return {"count": len(text.split())}
                if command == "unique_line_count":
                    return {"count": len(set(text.splitlines()))}
                raise PermissionError("unavailable command")
            if operation == "read":
                return {"text": text}
            if operation in ("move", "delete"):
                delta = max(1, len(text.splitlines()))
                self.charge(ctx, args, delta)
                verify()
                if dest:
                    # Same configured root, exclusive destination. Never overwrite an unrelated file.
                    with directory(root, dest) as target:
                        os.link(parts[-1], dest[-1], src_dir_fd=fd, dst_dir_fd=target, follow_symlinks=False)
                os.unlink(parts[-1], dir_fd=fd)
                return {"changed_lines": delta}
            data = args["text"].encode()
            if len(data) > limit:
                raise PermissionError("oversized output")
            delta = line_delta(text, args["text"])
            self.charge(ctx, args, delta)
            temp = ".opa-" + secrets.token_hex(12)
            tmp = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(tmp, "wb") as stream:
                    stream.write(data)
                verify()
                os.replace(temp, parts[-1], src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass
            return {"changed_lines": delta}
