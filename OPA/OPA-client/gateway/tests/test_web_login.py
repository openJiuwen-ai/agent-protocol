"""Browser identity must never select an arbitrary OPA owner or retain a previous login."""
import asyncio
import json
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import pytest

from opa_gateway_plugins.native_gateway import web_login


def browser():
    app = web_login.WebLogin({}, "local-web")
    channel = Obj(register_method=Mock(), send_response=AsyncMock())
    app.register_web(channel)
    app.bind_client(Obj(opa_connection=("worker", "one")))
    methods = {call.args[0]: call.args[1] for call in channel.register_method.call_args_list
               if call.kwargs["local_only"]}
    owner = Obj(verified_user_id="local-web")

    async def call(ws=owner, method="opa.session.recover", **params):
        await methods[method](ws, "request", params, None)
        return channel.send_response.call_args.kwargs

    return app, call


def signup(app):
    return dict(method="opa.session.register", username="Sun.Lan", password="test-only", agent="a-sun-lan",
                profile="sun.lan 的名片", visible=False, epoch=app.epoch)


@pytest.mark.asyncio
async def test_register_only_local_signed_out_current_epoch(monkeypatch):
    app, call = browser()
    register = AsyncMock(return_value="created")
    monkeypatch.setattr(web_login, "create_account", register)
    args = signup(app)
    for ws in (Obj(verified_user_id="wrong"), Obj(verified_user_id=app.uid, is_http_outbound=True),
               Obj(verified_user_id=app.uid, closed=True)):
        assert not (await call(ws, **args))["ok"]
    for extra in (dict(role="admin"), dict(permissions=[]), dict(epoch="stale"), dict(url="https://other.org")):
        assert not (await call(**{**args, **extra}))["ok"]
    for extra in (dict(username="bad/account"), dict(password=""), dict(agent="bad.name"), dict(visible=1),
                  dict(profile=" "), dict(profile="bad\nname")):
        assert (await call(**{**args, **extra}))["payload"] == {"registration": "invalid"}
    async with app.lock:
        assert not (await call(**args))["ok"]
    activate(app)
    assert not (await call(**args))["ok"]
    register.assert_not_called()
    await app.logout()
    args = signup(app)
    result = await call(**args)
    assert result["payload"] == dict(registration="created", username="sun.lan", epoch=app.epoch)
    assert not app.current and args["epoch"] != app.epoch
    assert not (await call(**args))["ok"]
    register.assert_awaited_once_with(app.config, "sun.lan", "test-only", "a-sun-lan", "sun.lan 的名片", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("code,expected", [
    ("FORBIDDEN", "closed"), ("ALREADY_EXISTS", "taken"), ("INVALID_PARAMS", "invalid"),
    ("INTERNAL_ERROR", "unknown"), ("timeout", "unknown"), ("uncorrelated", "unknown"), ("ok", "created"),
])
async def test_anonymous_registration_rpc(monkeypatch, code, expected):
    app, call = browser()
    app.config.update(organization_center_ca_file=None, organization_center_url="https://example.org/opa/v1/center",
                      send={"relay_url": "wss://example.org/opa/v1/relay"})
    requests = []

    async def send(client, request, *, follow_redirects):
        requests.append(request)
        if code == "timeout":
            raise TimeoutError("test-only")
        body = json.loads(request.content)
        packet = dict(jsonrpc="2.0", id=body["id"])
        if code in ("ok", "uncorrelated"):
            packet["result"] = dict(username="sun.lan", userRevision="u1", revision="r1")
            if code == "uncorrelated":
                packet["id"] = "other"
        else:
            packet["error"] = dict(message="test-only", data=dict(errorCode=code))
        return web_login.httpx.Response(200, request=request, json=packet)

    monkeypatch.setattr(web_login.httpx.AsyncClient, "send", send)
    args = signup(app)
    result = await call(**args)
    assert result["payload"]["registration"] == expected
    assert "test-only" not in str(result) and not app.current
    assert (args["epoch"] != app.epoch) == (expected in ("unknown", "created"))
    request, = requests
    assert str(request.url) == app.config["organization_center_url"] and request.method == "POST"
    assert "cookie" not in request.headers and "authorization" not in request.headers
    body = json.loads(request.content)
    assert body["method"] == "Create"
    assert body["params"] == dict(resource="user", data=dict(username="sun.lan", password="test-only",
        agent=dict(name="a-sun-lan", profile=dict(name="sun.lan 的名片", visible=False))))


def activate(app):
    app.agent = "a/desk@example.org"
    app.cards = ["work"]
    binding = Obj(expired=False, session_end=1000)
    center = Obj(sessions={app.agent: binding}, is_active=lambda *_: True)
    app.current = Obj(mapping={app.uid: "a"}, registry_transport=Obj(center=center, ready=True),
                      service=Obj(db=Obj(rows=lambda _: [{"session": "secret"}])),
                      bridge=Obj(logout=AsyncMock(return_value=True)), close=AsyncMock())


@pytest.mark.asyncio
async def test_local_principal_and_login_arguments():
    app, call = browser()
    status = (await call())["payload"]
    assert status["state"] == "login_required" and status["account"] is None
    app.login = AsyncMock()
    args = dict(username="User", password="private", epoch=status["epoch"])
    for ws in (Obj(verified_user_id="User"), Obj(verified_user_id=app.uid, is_http_outbound=True),
               Obj(verified_user_id=app.uid, closed=True)):
        assert not (await call(ws, **args))["ok"]
    for extra in (dict(agent="wrong"), dict(profiles={}), dict(epoch="wrong"), dict(username="../a")):
        assert not (await call(**{**args, **extra}))["ok"]
    async with app.lock:
        assert not (await call(**args))["ok"]
    app.login.assert_not_called()
    app.login.side_effect = ValueError("private")
    assert await call(**args) == dict(ok=False, error="login_failed")
    assert app.login.await_args.args[:2] == ("user", "private")
    assert not app.mapping
    assert not app.restricted(Obj(session_id="chat", params={"query": "hello"}))
    assert app.restricted(Obj(session_id="chat", params={"plugin_names": ["opa-collaboration-owner"]}))
    assert not (await call(method="opa.owner.snapshot"))["ok"]


@pytest.mark.asyncio
async def test_signout_invalidates_old_requests_and_protects_secretary(monkeypatch):
    app, call = browser()
    activate(app)
    previous = app.current
    epoch = app.epoch
    assert not (await call(username="b", password="x", epoch=epoch))["ok"]
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        started.set()
        await resume.wait()
        return {"private": True}

    monkeypatch.setattr(web_login, "owner_view", slow)
    read = asyncio.create_task(call(method="opa.session.view", view="calendar", epoch=epoch))
    await asyncio.wait_for(started.wait(), 2)
    result = (await call(action="logout", epoch=epoch))["payload"]
    assert result["logoutConfirmed"] and result["epoch"] != epoch
    previous.bridge.logout.assert_awaited_once_with(app.agent)
    previous.close.assert_awaited_once()
    assert not app.mapping and app.restricted(Obj(session_id=None, params={"session_ids": ["secret"]}))
    activate(app)
    resume.set()
    assert await read == dict(ok=False, error="view_unavailable")
    assert not (await call(action="logout", epoch=epoch))["ok"]
    assert not (await call(method="opa.session.view", view="secretary", epoch=epoch))["ok"]
    app.current.bridge.logout.assert_not_called()
    await app.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["no_default", "online", "foreign", None])
async def test_authenticated_directory_discovery(monkeypatch, problem):
    config = dict(organization_center_ca_file=None, organization_center_url="https://example.org/opa/v1/center",
                  send={"relay_url": "wss://example.org/opa/v1/relay"}, organization="example.org")
    calls = []

    async def rpc(self, method, params, *, cookies):
        calls.append(method)
        if method == "CreateSession":
            return {"purpose": "management"}
        if method == "CloseSession":
            return {"closed": True}
        assert params["filter"]["username"] == "user"
        if params["resource"] == "user":
            return dict(items=[dict(username="user", defaultAgent=None if problem == "no_default" else "desk",
                                    enabled=True, userRevision="r1")])
        if params["resource"] == "agent":
            return dict(items=[dict(username="user", name="desk", route="active" if problem == "online" else None)])
        assert params["filter"]["agent"] == "desk"
        row = dict(username="user", agent="other" if problem == "foreign" else "desk", enabled=True, visible=True)
        if "cursor" not in params:
            return dict(items=[dict(row, name="work"), dict(row, name="private", visible=False)], nextCursor="next")
        return dict(items=[dict(row, name="my card"), dict(row, name="disabled", enabled=False)])

    monkeypatch.setattr(web_login.RegistrySession, "rpc", rpc)
    if problem:
        with pytest.raises(PermissionError):
            await web_login.discover(config, "user", "test")
    else:
        assert await web_login.discover(config, "user", "test") == (
            "user/desk@example.org", "r1", ["work", "my card"])
    assert calls[-1] == "CloseSession"
