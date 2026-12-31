"""Local standalone calendar and installed plugin contract. No external accounts."""
from dataclasses import replace
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from opa_gateway_plugins.calendars import CalendarClient, CalendarIdentity, NotConfigured, calendar_for

ALICE = CalendarIdentity("example.org", "alice", "desk", "u1")
BOB = CalendarIdentity("example.org", "bob", "guest", "u2")
EVENT = dict(id="review", organizer="desk", participants=["desk", "guest"], title="项目评审",
             start="2030-06-30T23:30:00+08:00", end="2030-07-01T00:30:00+08:00")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key in ("OPA_CALENDAR_PROVIDER", "OPA_CALENDAR_BINDINGS", "OPA_AGENDA_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPA_CALENDAR_MOCK_ROOT", str(tmp_path / "mock"))
    monkeypatch.delenv("OPA_AGENDA_SCRIPT", raising=False)


def test_opt_in_out(monkeypatch, tmp_path):
    with pytest.raises(NotConfigured):
        calendar_for(ALICE)
    monkeypatch.setenv("OPA_CALENDAR_PROVIDER", "off")
    monkeypatch.setenv("OPA_CALENDAR_BINDINGS", str(tmp_path / "absent"))
    with pytest.raises(NotConfigured):
        calendar_for(ALICE)
    assert not (tmp_path / "mock").exists()


@pytest.mark.parametrize("name", ["mock", "agenda"])
def test_no_packaged_fallback(monkeypatch, name):
    monkeypatch.setenv("OPA_CALENDAR_PROVIDER", name)
    with pytest.raises(NotConfigured):
        calendar_for(ALICE)


@pytest.fixture
def plugins(tmp_path, monkeypatch):
    # Discover two separate adapters via real package metadata. Only vendor calls are doubles.
    metadata = tmp_path / "calendar_fixture-1.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: calendar-fixture\nVersion: 1\n")
    (metadata / "entry_points.txt").write_text(
        "[opa_tool.calendars.v1]\nfixture-api = calendar_fixture:api\nfixture-mcp = calendar_fixture:mcp\n")
    (tmp_path / "calendar_fixture.py").write_text("""
from types import SimpleNamespace

def api(identity, connection):
    async def month(key):
        return await request(connection, identity.address, key)
    return SimpleNamespace(capabilities=frozenset({"month"}), month=month)

def mcp(identity, connection):
    async def free(start, end, minutes):
        return await call_tool(connection, "availability", dict(start=start, end=end, minutes=minutes))
    return SimpleNamespace(capabilities=frozenset({"free"}), free=free)
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    import calendar_fixture
    monkeypatch.setattr(calendar_fixture, "request", AsyncMock(return_value=[dict(EVENT, token="private")]),
                        raising=False)
    monkeypatch.setattr(calendar_fixture, "call_tool", AsyncMock(return_value=[EVENT]), raising=False)
    file = tmp_path / "bindings.json"
    file.write_text(json.dumps({
        ALICE.address: dict(provider="fixture-api", revision="u1", connection="desk-api"),
        BOB.address: dict(provider="fixture-mcp", revision="u2", connection="guest-mcp")
    }))
    monkeypatch.setenv("OPA_CALENDAR_PROVIDER", "mock")
    monkeypatch.setenv("OPA_CALENDAR_BINDINGS", str(file))
    return calendar_fixture, file


@pytest.mark.asyncio
async def test_scoped_plugins(plugins):
    fixture, _ = plugins
    api, mcp = calendar_for(ALICE), calendar_for(BOB)
    assert await api.month("2030-07") == [EVENT]
    fixture.request.assert_awaited_once_with("desk-api", ALICE.address, "2030-07")
    with pytest.raises(PermissionError):
        await api.write(EVENT)
    with pytest.raises(PermissionError):
        await mcp.month("2030-07")
    start, end = EVENT["start"], EVENT["end"]
    args = datetime.fromisoformat(start), datetime.fromisoformat(end), 20
    assert await mcp.free(*args) == [dict(start=start, end=end)]
    fixture.call_tool.assert_awaited_once_with("guest-mcp", "availability", dict(start=start, end=end, minutes=20))
    fixture.call_tool.return_value = [dict(EVENT, end="2030-07-01T02:00:00+08:00")]
    with pytest.raises(PermissionError):
        await mcp.free(*args)
    fixture.request.return_value = [dict(EVENT, end="2030-07-01T00:00:00")]
    with pytest.raises(PermissionError):
        await api.month("2030-06")
    fixture.request.return_value = [dict(EVENT, end="2030-07-01T00:00:00+08:00")]
    assert await api.month("2030-07") == []
    fixture.request.side_effect = RuntimeError("private")
    with pytest.raises(PermissionError) as err:
        await api.month("2030-07")
    assert "private" not in str(err.value)


def test_no_mock_fallback_on_bad_binding(plugins, tmp_path):
    _, file = plugins
    with pytest.raises(NotConfigured):
        calendar_for(replace(ALICE, username="other"))
    with pytest.raises(PermissionError):
        calendar_for(replace(ALICE, revision="new"))
    for name in ["missing-plugin", "mock", "../invalid"]:
        file.write_text(json.dumps({ALICE.address: dict(provider=name, revision="u1", connection="desk")}))
        with pytest.raises(PermissionError):
            calendar_for(ALICE)
    assert not (tmp_path / "mock").exists()


@pytest.mark.asyncio
async def test_write_requires_exact_readback():
    adapter = SimpleNamespace(capabilities=frozenset({"put"}), put=AsyncMock(), get=AsyncMock())
    client = CalendarClient("desk", "test", adapter)
    with pytest.raises(PermissionError):
        await client.write(EVENT)
    adapter.put.assert_not_awaited()
    adapter.capabilities = frozenset({"put", "get"})
    for changes in [dict(owner="wrong"), dict(version=True), dict(title="wrong"), dict(id="wrong")]:
        adapter.get.return_value = {**EVENT, "owner": "desk", "version": 1, **changes}
        with pytest.raises(PermissionError, match="unverified"):
            await client.write(EVENT)
        adapter.get.assert_awaited_with(EVENT["id"])
