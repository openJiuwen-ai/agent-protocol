"""Gateway logins and connection-bound leases with an isolated OPA-center stub."""
import asyncio
import ssl

import pytest
import pytest_asyncio

from opa_service.core.center import CenterClient
from opa_service.core.registry import RegistrySession
from opa_service.directory import DirectoryUnavailable


AGENT = "alice/work@example.org"
ROUTE = "r-" + "a" * 32
CREDENTIALS = dict(username="Alice", password="test-only")
EXPIRES = "2030-01-01T00:00:00Z"


def center(**options):
    config = dict(endpoint="https://example.org/opa/v1/center", gateway_id="gw",
                  relay_url="wss://example.org/opa/v1/relay", agents=[AGENT],
                  tls=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), clock=lambda: 10)
    return CenterClient(**{**config, **options})


@pytest.mark.parametrize("options", [
    {"agents": []}, {"agents": [AGENT, "alice/home@example.org"]},
    {"agents": [AGENT, "bob/work@example.net"]}, {"relay_url": "ws://example.org/relay"},
    {"endpoint": "https://example.org/other"}, {"endpoint": "http://example.org/opa/v1/center"},
    {"tls": ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)},
])
def test_invalid_host_configuration(options):
    with pytest.raises(ValueError):
        center(**options)


@pytest_asyncio.fixture
async def client(monkeypatch):
    calls = []
    row = dict(username="alice", name="work", route=None)

    async def rpc(session, method, params, *, cookies=None):
        calls.append((session, method, cookies is not None))
        if method == "CreateSession":
            if cookies is not None:
                return dict(purpose="management")
            if params["password"] == "bad":
                raise DirectoryUnavailable("login failed")
            assert params["agents"] == ["work"]
            return dict(purpose="binding", agents=["work"], accessToken="test", sessionExpiresAt=EXPIRES)
        if method == "CloseSession":
            if cookies is not None or not session.seq:
                assert params == {}
            else:
                assert params["seq"] == session.seq + 1 and "sig" in params
            return dict(closed=True) if cookies is not None else dict(agents=[])
        if method == "ReportHeartbeat":
            assert params["seq"] == session.seq + 1
            if session.seq:
                assert "sig" in params
            else:
                assert params["publicKeys"] == [session.public_key]
            version = session.version + int("route" in params)
            row.update(username="alice", name="work")
            row.update(route=params.get("route", session.route), bindingVersion=version, expiresAt=EXPIRES,
                       keys=[dict(kid="k1", publicKey=session.public_key)])
            return dict(agents=["work"], kids=["k1"], bindingVersion=version, expiresAt=EXPIRES)
        assert method == "Query"
        if params["resource"] == "user":
            return dict(items=[dict(username="alice", enabled=True)])
        assert params["resource"] == "agent"
        if cookies is None:
            assert params["filter"] == dict(username="alice", name="work")
        return dict(items=[row])

    monkeypatch.setattr(RegistrySession, "rpc", rpc)
    gateway = center()
    await gateway.start()
    try:
        yield gateway, calls, row
    finally:
        await gateway.stop()


@pytest.mark.asyncio
async def test_login_only_creates_a_pending_session_and_stop_closes_it(client):
    gateway, calls, _ = client
    assert await gateway.login(CREDENTIALS, "web") == dict(agent_id=AGENT, owner="alice@example.org")
    session = gateway.sessions[AGENT]
    assert session.agent == "work" and session.route is None and session.seq == 0
    await gateway.stop()
    assert not gateway.sessions and not session.token
    assert [(method, management) for _, method, management in calls] == [
        ("CreateSession", True), ("Query", True), ("CloseSession", True),
        ("CreateSession", False), ("CloseSession", False),
    ]


@pytest.mark.asyncio
async def test_relogin_replaces_pending_session_only_after_success(client):
    gateway, calls, _ = client
    await gateway.login(CREDENTIALS, "web")
    first = gateway.sessions[AGENT]
    with pytest.raises(DirectoryUnavailable):
        await gateway.login(dict(CREDENTIALS, password="bad"), "another")
    assert gateway.sessions[AGENT] is first and first.token
    await gateway.login(CREDENTIALS, "another")
    assert calls[-1] == (first, "CloseSession", False)
    assert first.token is None and gateway.sessions[AGENT].public_key != first.public_key


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials,connection", [
    (dict(CREDENTIALS, username="bob"), "web"), (dict(CREDENTIALS, replace=True), "web"),
    (CREDENTIALS, " "), (None, "web"), (dict(CREDENTIALS, password=None), "web"),
])
async def test_reject_untrusted_login_before_contacting_center(client, credentials, connection):
    gateway, calls, _ = client
    with pytest.raises(PermissionError):
        await gateway.login(credentials, connection)
    assert not calls and not gateway.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,error", [
    (dict(name="other"), PermissionError), (dict(username="bob"), DirectoryUnavailable),
    (dict(route=ROUTE), DirectoryUnavailable),
])
async def test_reject_mismatched_or_online_agent_and_close_management_session(client, changes, error):
    gateway, calls, row = client
    row.update(changes)
    with pytest.raises(error):
        await gateway.login(CREDENTIALS, "web")
    assert not gateway.sessions
    assert [(method, management) for _, method, management in calls] == [
        ("CreateSession", True), ("Query", True), ("CloseSession", True),
    ]


@pytest.mark.asyncio
async def test_only_current_connection_can_publish_and_renew(client):
    gateway, calls, row = client
    with pytest.raises(PermissionError):
        gateway.attach(AGENT, "first")
    await gateway.login(CREDENTIALS, "web")
    with pytest.raises(PermissionError):
        gateway.attach(AGENT, " ")
    gateway.attach(AGENT, "first")
    await gateway.heartbeat(AGENT, "first")
    assert row["route"] is None
    gateway.route = ROUTE
    await gateway.heartbeat(AGENT, "first")
    assert gateway.is_active(AGENT, "first") and row["route"] == ROUTE
    gateway.attach(AGENT, "second")
    gateway.detach(AGENT, "first")
    await gateway.heartbeat(AGENT, "first")
    assert gateway.sessions[AGENT].seq == 1
    assert not gateway.is_active(AGENT, "first") and not gateway.is_active(AGENT, "second")
    await gateway.heartbeat(AGENT, "second")
    assert gateway.is_active(AGENT, "second")
    assert [method for _, method, _ in calls[-3:]] == ["ReportHeartbeat", "Query", "Query"]
    await gateway.heartbeat(AGENT, "second")
    assert calls[-1][1] == "ReportHeartbeat" and row["bindingVersion"] == 1
    gateway.detach(AGENT, "second")
    assert not gateway.is_active(AGENT, "second")
    await gateway.heartbeat(AGENT, "second")
    assert gateway.sessions[AGENT].seq == 3


@pytest.mark.asyncio
async def test_changed_route_and_expired_lease_require_republication(client):
    gateway, _, row = client
    await gateway.login(CREDENTIALS, "web")
    gateway.attach(AGENT, "one")
    gateway.route = ROUTE
    await gateway.heartbeat(AGENT, "one")
    gateway.route = "r-" + "b" * 32
    assert not gateway.is_active(AGENT, "one")
    await gateway.heartbeat(AGENT, "one")
    assert gateway.is_active(AGENT, "one")
    assert row["bindingVersion"] == 2 and row["route"] == gateway.route
    gateway.sessions[AGENT].expiry = gateway.clock()
    assert not gateway.is_active(AGENT, "one")
    await gateway.stop()
    assert gateway.route is None and not gateway.is_active(AGENT, "one")


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    dict(name="other"), dict(username="other"), dict(route=None), dict(bindingVersion=2),
    dict(keys=[]), dict(expiresAt="1970-01-01T00:00:10Z"),
])
async def test_failed_readback_cannot_activate_connection(client, monkeypatch, changes):
    gateway, _, row = client
    await gateway.login(CREDENTIALS, "web")
    gateway.attach(AGENT, "one")
    gateway.route = ROUTE
    binding = gateway.sessions[AGENT]
    original = binding.current_user

    async def changed():
        await original()
        row.update(changes)

    monkeypatch.setattr(binding, "current_user", changed)
    with pytest.raises(PermissionError, match="published identity"):
        await gateway.heartbeat(AGENT, "one")
    assert not gateway.is_active(AGENT, "one")
    monkeypatch.setattr(binding, "current_user", original)
    await gateway.heartbeat(AGENT, "one")
    assert gateway.is_active(AGENT, "one")


@pytest.mark.asyncio
async def test_renewal_failure_invalidates_local_lease(client, monkeypatch):
    gateway, calls, _ = client
    await gateway.login(CREDENTIALS, "web")
    gateway.attach(AGENT, "one")
    gateway.route = ROUTE
    await gateway.heartbeat(AGENT, "one")
    binding = gateway.sessions[AGENT]

    async def fail(route):
        raise DirectoryUnavailable("lost heartbeat")

    with monkeypatch.context() as patch:
        patch.setattr(binding, "heartbeat", fail)
        with pytest.raises(DirectoryUnavailable):
            await gateway.heartbeat(AGENT, "one")
    assert not gateway.is_active(AGENT, "one")
    await gateway.heartbeat(AGENT, "one")
    assert [method for _, method, _ in calls[-3:]] == ["ReportHeartbeat", "Query", "Query"]
    assert gateway.is_active(AGENT, "one")


@pytest.mark.asyncio
async def test_disconnect_during_readback_cannot_activate_another_connection(client, monkeypatch):
    gateway, _, _ = client
    await gateway.login(CREDENTIALS, "web")
    gateway.attach(AGENT, "one")
    gateway.route = ROUTE
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed_query():
        entered.set()
        await resume.wait()

    monkeypatch.setattr(gateway.sessions[AGENT], "current_user", delayed_query)
    async with asyncio.timeout(5):
        pending = asyncio.create_task(gateway.heartbeat(AGENT, "one"))
        await entered.wait()
        gateway.detach(AGENT, "one")
        gateway.attach(AGENT, "two")
        resume.set()
        await pending
    assert not gateway.is_active(AGENT, "one") and not gateway.is_active(AGENT, "two")


@pytest.mark.asyncio
async def test_expired_session_stops_renewing_until_login(client):
    gateway, calls, row = client
    await gateway.login(CREDENTIALS, "web")
    gateway.attach(AGENT, "one")
    gateway.route = ROUTE
    await gateway.heartbeat(AGENT, "one")
    previous = gateway.sessions[AGENT]
    previous.session_end = gateway.clock()
    before = len(calls)
    await gateway.heartbeat(AGENT, "one")
    assert len(calls) == before and gateway.requires_login(AGENT)
    assert not gateway.is_active(AGENT, "one")
    await gateway.login(CREDENTIALS, "one")
    gateway.attach(AGENT, "one")
    await gateway.heartbeat(AGENT, "one")
    assert gateway.is_active(AGENT, "one") and not gateway.requires_login(AGENT)


@pytest.mark.asyncio
@pytest.mark.parametrize("code,expired", [("UNAUTHENTICATED", True), ("LEASE_EXPIRED", False)])
async def test_correlated_heartbeat_rejection(code, expired):
    import httpx
    import json

    async def respond(request):
        body = json.loads(request.content)
        return httpx.Response(200, json=dict(jsonrpc="2.0", id=body["id"],
                                             error=dict(data=dict(errorCode=code))))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = RegistrySession(client, "https://example.org/opa/v1/center",
                                  "wss://example.org/opa/v1/relay", "alice", None, "key")
        session.token = "test"
        session.expiry = 123
        session.pending = {"seq": 1, "route": ROUTE, "publicKeys": ["MCowBQYDK2VwAyEA" + "A" * 43]}
        with pytest.raises(DirectoryUnavailable):
            await session.heartbeat(ROUTE)
        assert session.expired is expired and session.expiry == 0
        if not expired:
            assert session.pending is None

@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_explicit_logout_stops_renewal_and_reports_center_confirmation(client, monkeypatch, failure):
    gateway, calls, _ = client
    await gateway.login(CREDENTIALS, "web")
    gateway.route = ROUTE
    gateway.attach(AGENT, "worker")
    await gateway.heartbeat(AGENT, "worker")
    assert gateway.is_active(AGENT, "worker")
    session = gateway.sessions[AGENT]

    async def offline(method, params):
        assert method == "CloseSession"
        raise DirectoryUnavailable("center unreachable")

    if failure:
        monkeypatch.setattr(session, "rpc", offline)
    assert await gateway.logout(AGENT) is (not failure)
    if not failure:
        assert calls[-1] == (session, "CloseSession", False)
    assert session.token is None and gateway.requires_login(AGENT)
    assert not gateway.is_active(AGENT, "worker") and gateway.keys[AGENT] is None
    with pytest.raises(PermissionError):
        await gateway.heartbeat(AGENT, "worker")
