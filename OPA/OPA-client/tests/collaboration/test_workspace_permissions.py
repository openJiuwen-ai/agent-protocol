"""Check the execution boundary independently of the host's tool allow/ask settings."""
from uuid import uuid4

import pytest

from opa_gateway_plugins.collaboration.extended.batch import blocked_calls
from opa_gateway_plugins.collaboration.bridge import WaitingPoint
from test_phase2 import app, call, secretary

pytestmark = pytest.mark.asyncio


def with_files(app, tmp_path):
    shared = (tmp_path / "team").resolve()
    shared.mkdir()
    (shared / "public.txt").write_text("approved share")
    files = dict(read=["a.txt", "blocked/key.txt"], write=["a.txt", "b.txt"], move=["a.txt"],
                 delete=["b.txt"], deny=["blocked"], commands=["line_count", "unique_line_count"],
                 max_changed_lines=30)
    modes = ["secretary_write", "secretary_command", "secretary_external"]
    resources = dict(files, shares={"team": dict(root=str(shared), read=["public.txt"], write=["a.txt"])},
                     session_tools=modes, preapproved=modes)
    ctx = secretary(app, policy=dict(resources=resources))
    assert ctx.options["session_tools"] == []
    return ctx, shared


async def test_each_mutation_needs_a_separate_native_decision(app, tmp_path):
    ctx, _ = with_files(app, tmp_path)
    root = app.store.root
    for action, path, extra in [("write", "a.txt", dict(text="first")),
                                ("write", "a.txt", dict(text="updated")),
                                ("move", "a.txt", dict(destination="b.txt")),
                                ("delete", "b.txt", {})]:
        args = dict(action=action, path=path, **extra)
        before = {p.name: p.read_bytes() for p in root.glob("*.txt")}
        assert "error" in await call(app, ctx, "secretary_write", args)
        assert before == {p.name: p.read_bytes() for p in root.glob("*.txt")}
        assert "changed_lines" in await call(app, ctx, "secretary_write", args, native_ok=True)
        if action == "write":
            assert (await call(app, ctx, "secretary_read", dict(path=path)))["text"] == extra["text"]
        elif action == "move":
            assert not (root / path).exists() and (root / "b.txt").read_text() == "updated"
    assert not list(root.glob("*.txt"))


async def test_approved_share_read_and_mutation_are_not_session_grants(app, tmp_path):
    ctx, shared = with_files(app, tmp_path)
    for args in (dict(share="team", path="public.txt", action="read"),
                 dict(share="team", path="a.txt", action="write", text="new")):
        assert "error" in await call(app, ctx, "secretary_external", args)
        ok = await call(app, ctx, "secretary_external", args, native_ok=True)
        assert ok == ({"text": "approved share"} if args["action"] == "read" else {"changed_lines": 1})
        assert "error" in await call(app, ctx, "secretary_external", args)
    assert (shared / "a.txt").read_text() == "new"
    assert not (app.store.root / "a.txt").exists()


async def test_approval_cannot_override_forbidden_path_alias_or_link(app, tmp_path):
    ctx, shared = with_files(app, tmp_path)
    private = app.store.root / "blocked"
    private.mkdir()
    secret = private / "key.txt"
    secret.write_text("private")
    assert "error" in await call(app, ctx, "secretary_read", dict(path="blocked/key.txt"), native_ok=True)
    access = dict(action="read", share="team", path="public.txt")
    rules = ctx.options["resources"]["shares"]["team"]
    for path in ("../key.txt", str(secret), ".hidden", "dir/../public.txt", "unauthorized"):
        if path != "unauthorized":
            rules["read"].append(path)
        assert "error" in await call(app, ctx, "secretary_external", dict(access, path=path), native_ok=True)
    assert "error" in await call(app, ctx, "secretary_external", dict(access, share="personal"), native_ok=True)
    (shared / "public.txt").unlink()
    (shared / "public.txt").symlink_to(secret)
    assert "error" in await call(app, ctx, "secretary_external", access, native_ok=True)
    rules.update(root=str(private), read=["key.txt"])
    assert "error" in await call(app, ctx, "secretary_external", dict(access, path="key.txt"), native_ok=True)
    assert secret.read_text() == "private"


async def test_move_cannot_overwrite_or_conflict_with_sibling_read(app, tmp_path):
    ctx, _ = with_files(app, tmp_path)
    source, target = app.store.root / "a.txt", app.store.root / "b.txt"
    source.write_text("source")
    target.write_text("target")
    args = dict(action="move", path="a.txt", destination="b.txt")
    assert "error" in await call(app, ctx, "secretary_write", args, native_ok=True)
    assert source.read_text() == "source" and target.read_text() == "target"
    events = {WaitingPoint(n, uuid4().hex, uuid4().hex, None): data for n, data in (
        ("secretary_write", args), ("secretary_read", dict(path="b.txt")))}
    assert blocked_calls(ctx, events, app.hook.actions.limits) == set(events)


@pytest.mark.parametrize("outcome,approved,expected", [
    ("allow", False, True), ("deny", True, False), ("confirm", False, False), ("confirm", True, True),
    ("timeout", False, False)])
async def test_command_decision_is_separate_from_file_and_egress_policy(app, tmp_path, outcome, approved, expected):
    ctx, _ = with_files(app, tmp_path)
    (app.store.root / "a.txt").write_text("x\nx\ny\n")
    args = dict(command="unique_line_count", path="a.txt")
    result = await call(app, ctx, "secretary_command", args, native_ok=approved, verdict=outcome)
    assert (result == {"count": 2}) == expected
    changed = await call(app, ctx, "secretary_command", args, proof_args=dict(args, path="b.txt"), native_ok=True)
    assert "error" in changed
    assert not app.service.sent and not app.service.inbox


@pytest.mark.parametrize("bad", ["state", "policy", "nested", "relative"])
async def test_invalid_shared_roots_fail_during_policy_load(app, tmp_path, bad):
    from pathlib import Path

    from opa_gateway_plugins.collaboration.policy import Policies
    from test_reply_policy import change

    root = (tmp_path / "shared").resolve()
    invalid = {"state": Path(app.policies.config["state_directory"]).resolve(),
               "policy": tmp_path.resolve(), "nested": root / "nested", "relative": Path("team")}
    change(app, tmp_path, resources={"shares": {"team": {"root": str(root)},
                                              "other": {"root": str(invalid[bad])}}})
    with pytest.raises(ValueError):
        Policies(app.policies.config, app.policies.path)
