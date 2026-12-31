import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from opa_service.confirmation import Confirmations
from opa_gateway_plugins.native_gateway.web_workbench import Workbench, calendar_month


@pytest.mark.asyncio
async def test_calendar_requires_bound_owner_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("OPA_WORKSPACE_HOME", raising=False)
    owner = SimpleNamespace(username="a")
    service = SimpleNamespace(principal=owner, meeting_host=SimpleNamespace(account="a", calendar=tmp_path))
    workbench = Workbench(service, {"uid": "a", "other": "b"})
    with pytest.raises(PermissionError):
        await workbench.call("other", "calendar", {"month": "2026-12"})
    with pytest.raises(ValueError, match="Missing calendar"):
        await workbench.call("uid", "calendar", {"month": "2026-12"})


def test_calendar_owner_and_month_boundaries(tmp_path):
    (tmp_path / ".opa-calendar.json").write_text('{"owner":"a","home":".agenda"}')
    home = tmp_path / ".agenda"
    home.mkdir()
    path = home / (sha256(b"a").hexdigest() + ".sqlite3")
    with sqlite3.connect(path) as db:
        db.execute("create table events(id, version, title, start, end, organizer, participants)")
        db.execute("create table superseded(id, version)")
        boundary = int(datetime(2026, 11, 30, 16, tzinfo=timezone.utc).timestamp()) * 1000000
        for key, delta in (("old", 0), ("cross", 1), ("moved", 2)):
            db.execute("insert into events values(?,1,'Review',?,?,'a','[]')",
                       (key, boundary - 60000000, boundary + delta * 60000000))
        db.execute("insert into superseded values('moved',1)")
    assert [row["id"] for row in calendar_month(tmp_path, "a", "2026-12")] == ["cross"]
    with pytest.raises(ValueError):
        calendar_month(tmp_path, "b", "2026-12")


@pytest.mark.asyncio
async def test_generic_approval_queue_and_identity():
    confirmations = Confirmations(AsyncMock(), Ed25519PrivateKey.generate(), "test")
    service = SimpleNamespace(confirmations=confirmations, meeting_host=None, accepts_secretary_updates=lambda _: True)
    view = Workbench(service, {"u": "a", "v": "b"})
    task = SimpleNamespace(target="a", requester="bob")
    requests = [asyncio.create_task(confirmations.request(str(i), task, {
        "purpose": "action", "summary": "read", "action": {"tool": "read", "params": {"file": i}}
    })) for i in range(2)]
    await asyncio.sleep(0)
    cards = (await view.call("u", "state", {}))["pending"]
    assert len(cards) == 2
    assert not (await view.call("v", "state", {}))["pending"]
    with pytest.raises(PermissionError):
        await view.call(None, "state", {"user_id": "u"})
    for i, card in enumerate(cards):
        data = dict(id=card["id"], digest=card["subject_digest"], decision=("approve", "decline")[i])
        with pytest.raises(PermissionError):
            await view.call("v", "decide", data)
        with pytest.raises(PermissionError):
            await view.call("u", "decide", dict(data, digest="bad"))
        await view.call("u", "decide", data)
        with pytest.raises(PermissionError):
            await view.call("u", "decide", data)
    results = await asyncio.gather(*requests)
    assert [r["decision"] for r in results] == ["approve", "decline"]
    assert (await view.call("u", "state", {}))["pending"] == []


@pytest.mark.asyncio
async def test_skill_tools_bound_roles_and_restart(tmp_path):
    from opa_service.legacy import LegacyOPAService
    from opa_service.state_store import OPAStateStore

    def create():
        store = OPAStateStore(tmp_path / "state.db", encrypt=json.dumps, decrypt=json.loads, audit_key=b"key")
        service = LegacyOPAService(None, None, state_store=store)
        service.messaging = SimpleNamespace(identities={"web-id": "alice"})
        return service, Workbench(service, {"web-id": "alice", "other": "bob"})

    service, view = create()
    service.bind_session("main", "web-id", "token")
    task = service.open_incoming_task("bob", "alice")
    service.bind_secretary("sec", "alice", "secret", task)
    policy = {"owner": ["opa_task"], "secretary": []}
    for invalid in ({"owner": []}, dict(policy, owner=["opa_notify"]), dict(policy, account="bob")):
        with pytest.raises(ValueError):
            await view.call("web-id", "save_skill_tools", invalid)
    with pytest.raises(PermissionError):
        await view.call("tui", "save_skill_tools", policy)
    await view.call("web-id", "save_skill_tools", policy)
    assert "tasks" in await service.dispatch(session="main", user="web-id", token="token",
                                             tool="opa_task", arguments={})
    with pytest.raises(PermissionError):
        await service.dispatch(session="main", user="web-id", token="token", tool="opa_find", arguments={})
    with pytest.raises(PermissionError):
        await service.dispatch(session="sec", user="alice", token="secret", tool="opa_close", arguments={"task": task})
    _, reopened = create()
    assert (await reopened.call("web-id", "skill_tools", {}))["enabled"] == policy
    defaults = await reopened.call("other", "skill_tools", {})
    assert defaults["enabled"] == defaults["tools"]
    await view.call("web-id", "save_skill_tools", defaults["tools"])
    assert (await service.dispatch(session="sec", user="alice", token="secret",
                                   tool="opa_close", arguments={"task": task}))["state"] == "completed"
    assert service.state_store.verify_audit()
