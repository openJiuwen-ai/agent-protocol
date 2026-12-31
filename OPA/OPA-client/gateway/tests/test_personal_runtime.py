"""Real OPARuntime, Service, GatewayBridge, workspace and Web handlers with local transport doubles."""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import yaml

from opa_service.core.protocol import timestamp, uid
from opa_service.core.registry import RegistrySession
from opa_service.directory import DirectoryUnavailable
from opa_service.core.relay import RelayTransport
from opa_gateway_plugins import workspace
from opa_gateway_plugins.collaboration import contracts as api
from opa_gateway_plugins.native_gateway import personal_login
from opa_gateway_plugins.native_gateway.runtime import OPARuntime
from opa_gateway_plugins.web_owner_extension import LocalOwner

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"


def personal_policy(example="meeting/bob"):
    data = yaml.safe_load((EXAMPLES / example / "policy.yaml").read_text("utf8"))
    data["send"] = [dict(agent="alice-agent", to="other", card="peer card", scope="协调可用时间")]
    profile, = data["profiles"].values()
    profile["reply"] = [dict(to="other/jiuwen@example.org", types=["ask", "final"], scope="仅回复空档")]
    return "# private copy\n" + yaml.safe_dump(data, allow_unicode=True)


@pytest_asyncio.fixture
async def browser(tmp_path, monkeypatch, request):
    from agent_gateway.auth import session_store
    from opa_gateway_plugins.native_gateway import storage

    monkeypatch.setattr(session_store, "auth_dir", lambda: tmp_path)
    monkeypatch.setattr(storage, "auth_dir", lambda: tmp_path)
    monkeypatch.setenv("OPA_BINDING_KEY", "local-test" * 6)
    monkeypatch.setenv("OPA_BINDING_MODE", "e2a")
    monkeypatch.setenv("OPA_LOCAL_ACCOUNT", "local")
    monkeypatch.setenv("OPA_WORKSPACE_HOME", str(tmp_path / "private"))
    monkeypatch.delenv("OPA_CALENDAR_PROVIDER", raising=False)
    versions = {"alice": "v1", "bob": "v2"}
    logins = []

    async def discover(config, user, password):
        return f"{user}/{user}-agent@example.org", versions[user], [user + "-card"]

    # Keep the native Service and CenterClient. Only the RPC boundary is simulated.
    calls = []
    published = {}

    async def registry_rpc(session, method, params, *, cookies=None):
        user = session.account
        name = user + "-agent"
        if cookies is not None:
            if method == "CreateSession":
                return {"purpose": "management"}
            if method == "CloseSession":
                return {"closed": True}
            assert method == "Query" and params["resource"] == "agent"
            return dict(items=[dict(username=user, name=name, route=None)])
        calls.append((method, params.get("resource")))
        if method == "CreateSession":
            logins.append(user)
            return dict(purpose="binding", accessToken="test", agents=[name],
                        sessionExpiresAt=timestamp(time.time()+600))
        if method == "CloseSession":
            published.pop(session, None)
            return {"agents": []}
        if method == "ReportHeartbeat":
            published[session] = dict(username=user, name=name, route=params.get("route", session.route),
                                      keys=[dict(kid="k1", publicKey=session.public_key)],
                                      bindingVersion=1, expiresAt=timestamp(time.time()+120))
            return dict(agents=[name], kids=["k1"], bindingVersion=1, expiresAt=published[session]["expiresAt"])
        if session not in published:
            raise DirectoryUnavailable("INVALID_STATE: pending binding cannot Query")
        assert method == "Query"
        if params["resource"] == "user":
            return dict(items=[dict(username=user, enabled=True, userRevision=versions[user], defaultAgent=name)])
        assert params["resource"] == "agent"
        return dict(items=[published[session]])

    async def start(relay, receive, page):
        relay.socket = NS(closed=False)
        relay.center.route = "r-" + "a" * 32

    monkeypatch.setattr(personal_login, "discover", discover)
    monkeypatch.setattr(RegistrySession, "rpc", registry_rpc)
    monkeypatch.setattr(RelayTransport, "start", start)
    policy = EXAMPLES / "meeting/alice/policy.yaml"
    accounts = tmp_path / "accounts.json"
    accounts.write_text(json.dumps({"alice/alice-agent@example.org": dict(
        userRevision="v1", policy_file=str(policy), policy_refs={"alice-card": "meeting"})}))
    settings = dict(enabled=True, mode="collaboration", personal_web=True, adapter="extensions_v2",
                    owner=dict(local_user="local"), web_account_login=True, account_file=str(accounts),
                    organization="example.org", organization_center_url="https://example.org/opa/v1/center",
                    organization_center_ca_file=None, send=dict(relay_url="wss://example.org/opa/v1/relay"))
    if getattr(request, "param", None) == "fixed":
        settings.update(web_account_login=False, personal_web=True,
                        managed_bindings={"alice": {"agent": "alice-agent", "organization": "example.org"}},
                        owner={"identity_mapping": {"local": "alice"}})
    if getattr(request, "param", None) == "setup":
        settings.pop("account_file")
        settings["workspace_setup"] = dict(examples=str(EXAMPLES), folders=str(tmp_path / "folders"))
    app = LocalOwner(settings)
    await app.initialize({})
    target = NS(endpoint="ws://127.0.0.1:1")
    peer = NS(verified_user_id="local", _jiuwen_ws_id="web", closed=False)
    methods = {}
    def register(name, handler, *, local_only):
        assert local_only and name not in methods
        methods[name] = handler
    channel = NS(register_method=register, ws_by_id=lambda key: peer if key == "web" else None,
                 clients=[peer], send_event=AsyncMock(), send_response=AsyncMock())
    web = app.runtime
    web.bind_client(NS(target=target, opa_connection=(target, "gen1"), refresh_opa_readiness=AsyncMock(),
                       send_sourced_stream=AsyncMock()))
    web.register_web(channel)
    await web.start()

    async def rpc(method, **params):
        await methods[method](peer, "rid", params, None)
        return channel.send_response.await_args.kwargs

    try:
        yield NS(web=web, rpc=rpc, peer=peer, versions=versions, logins=logins, channel=channel, calls=calls)
    finally:
        await web.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
@pytest.mark.parametrize("choice,resource", [("meeting/alice", "meeting-owner"),
                                             ("budget-qa/alice", "budget-summary")])
async def test_owner_only_binding_without_policy(browser, choice, resource):
    web, rpc = browser.web, browser.rpc
    await web.login("alice", "dummy", browser.peer)
    fields = dict(epoch=web.epoch, choice=choice, card="", policy="")
    preview = (await rpc("opa.session.workspace", action="preview", **fields))["payload"]
    assert not preview["policy"] and not preview["visitors"]
    result = (await rpc("opa.session.workspace", action="bind", approval=preview["approval"], **fields))["payload"]
    assert result["bound"] and not result["relogin"] and not result["policyConfigured"]
    assert not (Path(result["folder"]).parent / "policy.yaml").exists()
    for relogin in (False, True):
        if relogin:
            await web.logout()
            await web.login("alice", "dummy", browser.peer)
        assert web.status()["workspaceBound"] and not web.status()["policyConfigured"]
        assert web.current.policies._read() == {"profiles": {}}
        service = web.current.service
        catalog = workspace.attach(dict(tools=[]), service.expected)["catalog"]
        assert set(catalog["resources"]) == {resource}
        assert ("calendar" in catalog["tools"]) == (choice == "meeting/alice")
        with pytest.raises(PermissionError):
            service.core._profile(service.address, service.directory.ids["alice-agent", "alice-card"])


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
@pytest.mark.parametrize("policy", [False, True])
async def test_reset_web_copy(browser, policy, monkeypatch):
    web, rpc = browser.web, browser.rpc
    await web.login("alice", "dummy", browser.peer)
    name = "opa.session.workspace"
    fields = dict(epoch=web.epoch, choice="budget-qa/bob", card="alice-card" if policy else "",
                  policy=personal_policy() if policy else "")

    async def bind():
        preview = (await rpc(name, action="preview", **fields))["payload"]
        return (await rpc(name, action="bind", approval=preview["approval"], **fields))["payload"]

    folder = Path((await bind())["folder"])
    await web.logout()
    await web.login("alice", "dummy", browser.peer)
    current = web.current
    version = web.status()["workspaceResetVersion"]
    reset = dict(action="reset", version=version, epoch=web.epoch)
    for extra in (dict(epoch="old"), dict(version="old"), dict(username="bob")):
        assert not (await rpc(name, **(reset | extra)))["ok"]
    async with current.sessions.creating:
        assert (await rpc(name, **reset))["payload"]["reason"] == "reset_busy"
    original = workspace.database

    @contextmanager
    def fail_commit(write=False):
        with original(write) as db:
            yield db
            if write:
                raise OSError("commit failed")

    with monkeypatch.context() as patch:
        patch.setattr(workspace, "database", fail_commit)
        assert not (await rpc(name, **reset))["ok"]
    assert web.status()["workspaceResetVersion"] == version
    assert bool(current.service._profiles) == policy
    assert (await rpc(name, **reset))["payload"]["workspaceSetup"]
    assert web.current is current and web.epoch != reset["epoch"]
    assert not current.service._profiles and not web.status()["policyConfigured"]
    assert current.policies._read() == {"profiles": {}}
    assert (folder / "workspace.yaml").is_file()
    fields["epoch"] = web.epoch
    assert Path((await bind())["folder"]) != folder
    reset["epoch"] = web.epoch
    assert not (await rpc(name, **reset))["ok"]
    assert web.status()["workspaceBound"]


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
async def test_first_publication_through_authorized_window(browser, tmp_path):
    web, rpc = browser.web, browser.rpc
    name = "opa.session.workspace"
    assert not (await rpc(name, epoch=web.epoch, action="list"))["ok"]
    await web.login("alice", "dummy", browser.peer)
    epoch = web.epoch
    assert web.status()["workspaceSetup"]
    assert not (await rpc(name, epoch="old", action="list"))["ok"]
    browser.peer.closed = True
    assert not (await rpc(name, epoch=epoch, action="list"))["ok"]
    browser.peer.closed = False
    options = (await rpc(name, epoch=epoch, action="list"))["payload"]
    assert {"meeting/bob", "budget-qa/bob"} <= set(options["choices"])
    fields = dict(epoch=epoch, choice="meeting/bob", card="alice-card", policy=personal_policy())
    assert not (await rpc(name, action="preview", **dict(fields, choice="../other")))["ok"]
    preview = (await rpc(name, action="preview", **fields))["payload"]
    assert preview["visitors"] == ["other/jiuwen@example.org"]
    assert preview["policy"]["send"][0]["card"] == "peer card"
    assert preview["policy"]["reply"][0]["scope"] == "仅回复空档"
    assert preview["policy"]["disclosure"]["deny"] == ["内部密钥"]
    assert preview["policy"]["disclosure"]["softdeny"] == ["工资"]
    assert "calendar" in preview["tools"] and not web.status()["workspaceBound"]
    assert not (tmp_path / "folders").exists()
    assert not (await rpc(name, action="bind", approval="bad", **fields))["ok"]
    changed = dict(fields, policy=fields["policy"].replace("other", "changed"))
    assert not (await rpc(name, action="bind", approval=preview["approval"], **changed))["ok"]
    assert not (await rpc(name, action="preview", **dict(fields, card="other-card")))["ok"]
    commit = dict(fields, action="bind", approval=preview["approval"])
    current = web.current
    service, connection = current.service, current.connection.active
    logins = list(browser.logins)
    assert not web.status()["policyConfigured"]
    profile_id = service.directory.ids["alice-agent", "alice-card"]
    with pytest.raises(PermissionError):
        service.core._profile(service.address, profile_id)
    result = (await rpc(name, **commit))["payload"]
    assert result["bound"] and not result["relogin"] and result["policyConfigured"]
    assert web.current is current and web.epoch == epoch and logins == browser.logins
    assert current.connection.active is connection and current.service is service
    assert not (await rpc(name, **commit))["ok"]
    assert web.status()["workspaceBound"] and web.status()["policyConfigured"] and not web.status().get("workspaceSetup")
    stamp = await current.sessions.current_policy(principal=service.expected, card_name="alice-card")
    assert stamp.policy_ref == "meeting"
    version = service.core._profile(service.address, profile_id)
    assert version == (stamp.revision, stamp.restriction_epoch)
    first = workspace.binding(web.current.service.expected)
    assert Path(first["root"]).is_relative_to(tmp_path / "folders")
    assert first["root"] == result["folder"] and first["card"] == "alice-card"
    root = Path(first["root"])
    assert (root.parent / "policy.yaml").read_text("utf8") == fields["policy"]
    assert current.hook.policies.path == root.parent / "policy.yaml"
    assert current.hook.policies._read()["send"][0]["to"] == "other"
    assert not (root / "policy.yaml").exists()
    assert set(workspace.attach(dict(tools=[]), web.current.service.expected)["catalog"]["resources"]) == {"meeting-owner"}
    calendar = dict(view="calendar", month="2026-12")
    assert (await rpc("opa.session.view", epoch=epoch, **calendar))["payload"]["events"] == []
    turn = NS(origin="owner", card_name="alice-card")
    opts = dict(root=str(tmp_path / "receptions" / "isolated"), tools=[])
    assert "catalog" not in workspace.attach(opts.copy(), web.current.service.expected, turn, "foreign/jiuwen@example.org")
    exposed = workspace.attach(opts, web.current.service.expected, turn, "other/jiuwen@example.org")
    assert set(exposed["catalog"]["resources"]) == {"meeting-secretary"}
    await web.logout()
    await web.login("alice", "dummy", browser.peer)
    assert web.status()["policyConfigured"] and not web.status().get("workspaceSetup")
    assert workspace.binding(web.current.service.expected) == first
    assert web.current.service_config["policy_refs"] == {"alice-agent": {"alice-card": "meeting"}}
    assert web.current.service.core._profile(service.address, profile_id) == version
    assert not (await rpc(name, **commit))["ok"]
    await web.logout()
    browser.versions["alice"] = "another"
    await web.login("alice", "dummy", browser.peer)
    assert not web.status()["workspaceBound"] and not web.status()["policyConfigured"]
    assert not (await rpc(name, **dict(commit, epoch=web.epoch)))["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
async def test_binding_failure_restores_unconfigured_runtime(browser, tmp_path, monkeypatch):
    web, rpc = browser.web, browser.rpc
    await web.login("alice", "dummy", browser.peer)
    current = web.current
    svc, policies = current.service, current.policies
    name = "opa.session.workspace"
    fields = dict(epoch=web.epoch, choice="budget-qa/bob", card="alice-card", policy=personal_policy())
    preview = (await rpc(name, action="preview", **fields))["payload"]
    commit = dict(fields, action="bind", approval=preview["approval"])
    old_path, old_config = policies.path, dict(current.service_config)
    async with current.sessions.creating:
        failed = await rpc(name, **commit)
        assert not failed["ok"] and failed["payload"]["reason"] == "reception_busy"
    assert not workspace.binding(svc.expected)
    original = workspace.database
    activated = []

    @contextmanager
    def fail_commit(write=False):
        with original(write) as db:
            yield db
            if write:
                activated.append(bool(svc.core.profiles[svc.address]) and policies.path != old_path)
                raise OSError("commit failed")

    with monkeypatch.context() as patch:
        patch.setattr(workspace, "database", fail_commit)
        assert not (await rpc(name, **commit))["ok"]
    assert activated == [True]
    assert policies.publication is None and policies.path == old_path
    assert current.service_config == old_config and current.config["policy_file"] == str(old_path)
    assert not svc.core.profiles[svc.address] and not workspace.binding(svc.expected)
    assert web.status()["workspaceSetup"] and not web.status()["policyConfigured"]
    assert not list((tmp_path / "folders").rglob("bound-*"))
    assert (await rpc(name, **commit))["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
async def test_same_yaml_revision_does_not_upgrade_prior_tasks_or_approvals(browser):
    web, rpc = browser.web, browser.rpc
    await web.login("alice", "dummy", browser.peer)
    current = web.current
    svc, sessions = current.service, current.sessions
    core, principal = svc.core, svc.expected
    profile = svc.directory.ids[principal.agent, "alice-card"]
    name = "opa.session.workspace"
    fields = dict(epoch=web.epoch, choice="budget-qa/bob", card="alice-card", policy=personal_policy())
    view = (await rpc(name, action="preview", **fields))["payload"]
    source = yaml.safe_load(fields["policy"])["profiles"]["meeting"]
    prior = source["revision"], source["restriction_epoch"]
    now = time.time()
    msg = dict(conversation_id=uid("conv"), task=uid("tsk"), id=uid("msg"), seq=1, kind="request",
               to=svc.address, profile_id=profile, origin="owner", task_deadline=timestamp(now + 600),
               **{"from": dict(agent="other/other-agent@example.org")})
    with core.db.transaction():
        core.db.accept(msg, now, prior)
        task = core.db.get("in", msg["task"])
        core.db.put("in", msg["task"], dict(task, state="input_required"))
    rel = core.db.get("inbox", msg["conversation_id"])
    assert (await rpc(name, action="bind", approval=view["approval"], **fields))["ok"]
    live = core._profile(svc.address, profile)
    assert live != prior and core.db.get("inbox", rel["cid"]) == rel
    with pytest.raises(PermissionError, match="policy changed"), core.db.transaction():
        core.db.accept(dict(msg, seq=2, id=uid("msg")), now, live)
    grant = dict(agent=svc.address, profile_id=profile, session=rel["session"], cid=rel["cid"],
                 scope="session", delivery="delivered", result=dict(approved=True))
    assert not core.active_grant(grant)
    interaction = uid("cfm")
    with core.db.transaction():
        core.db.put("pending", interaction, dict(grant, task=msg["task"], interaction_id=interaction,
                                                state="pending", expires=now + 600))
    with pytest.raises(PermissionError, match="inactive interaction"):
        await core._decide(NS(agent=svc.address), dict(interaction_id=interaction, decision="approve"))
    assert core.db.get("pending", interaction)["state"] == "pending"
    new = dict(msg, conversation_id=uid("conv"), task=uid("tsk"), id=uid("msg"))
    with core.db.transaction():
        assert core.db.accept(new, now, live)["task_state"] == "working"
    binding = api.ConversationBinding(principal=principal, policy_ref="meeting", card_name="alice-card",
                                      conversation_id=new["conversation_id"])
    request = api.VerifiedRequest(origin="owner", message=dict(
        new, to="alice-agent/jiuwen@example.org", cardName="alice-card", valid_until=timestamp(now + 300),
        parts=[dict(type="text", text="查询空档")],
        **{"from": dict(agent="other/jiuwen@example.org", owner="other@example.org")}))
    stamp = await sessions.current_policy(principal=principal, card_name="alice-card")
    guard = api.ExecutionGuard(connection=current.connection.active, policy=stamp,
                               conversation_expires_at=datetime.fromtimestamp(now + 600, timezone.utc))
    sessions._rpc = AsyncMock(side_effect=[dict(project_id="project", project_dir="/isolated"),
                                           dict(session_id="new-secretary", persist_session=True)])
    with pytest.raises(PermissionError, match="invalid reception scope"):
        await sessions.open_secretary(binding, request, guard=replace(guard, policy=replace(stamp, revision=prior[0])))
    sessions._rpc.assert_not_awaited()
    assert (await sessions.open_secretary(binding, request, guard=guard)).session == "new-secretary"


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
async def test_private_material_changed_after_preview(browser):
    import shutil
    web, rpc = browser.web, browser.rpc
    await web.login("bob", "dummy", browser.peer)
    name, epoch = "opa.session.workspace", web.epoch
    inputs = Path((await rpc(name, epoch=epoch, action="list"))["payload"]["inputs"])
    template = shutil.copytree(EXAMPLES / "budget-qa/bob", inputs / "my-role")
    fields = dict(choice="个人/my-role", epoch=epoch, policy="", card="")
    preview = (await rpc(name, action="preview", **fields))["payload"]
    assert not preview["tools"] and not preview["policy"]
    material = next((template / "workspace/materials").glob("*.md"))
    material.write_text("updated")
    assert not (await rpc(name, action="bind", approval=preview["approval"], **fields))["ok"]
    updated = (await rpc(name, action="preview", **fields))["payload"]
    result = (await rpc(name, action="bind", approval=updated["approval"], **fields))["payload"]
    assert not result["relogin"] and web.status()["workspaceBound"]
    assert not web.status()["policyConfigured"]
    assert not (Path(result["folder"]).parent / "policy.yaml").exists()
    assert (Path(result["folder"]) / "materials" / material.name).read_text() == "updated"


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
async def test_policy_is_explicit_and_independent_of_folder(browser, tmp_path):
    import shutil
    web, rpc = browser.web, browser.rpc
    await web.login("alice", "dummy", browser.peer)
    name = "opa.session.workspace"
    inputs = Path((await rpc(name, epoch=web.epoch, action="list"))["payload"]["inputs"])
    shutil.copytree(EXAMPLES / "budget-qa/bob/workspace", inputs / "docs/workspace")
    fields = dict(epoch=web.epoch, choice="个人/docs", card="alice-card")
    assert not (await rpc(name, action="preview", **fields))["ok"]
    assert not (await rpc(name, action="preview", peers={}, **fields))["ok"]
    assert not (await rpc(name, action="preview", policy_file="/tmp/policy.yaml", **fields))["ok"]
    fields["policy"] = personal_policy("budget-qa/bob")
    view = (await rpc(name, action="preview", **fields))["payload"]
    assert view["policy"]["profile"] == "budget-qa"
    other = dict(fields, policy=fields["policy"] + "# changed file\n")
    assert not (await rpc(name, action="bind", approval=view["approval"], **other))["ok"]
    assert not web.status()["workspaceBound"]
    assert (await rpc(name, action="bind", approval=view["approval"], **fields))["ok"]
    await web.logout()
    await web.login("alice", "dummy", browser.peer)
    assert web.current.service_config["policy_refs"] == {"alice-agent": {"alice-card": "budget-qa"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
async def test_policy_rejected_before_publication(browser, tmp_path):
    web, rpc = browser.web, browser.rpc
    await web.login("alice", "dummy", browser.peer)
    fields = dict(epoch=web.epoch, choice="meeting/bob", card="alice-card")
    text = personal_policy()
    bad = [
        ("", "invalid_file"),
        ("工" * 22000, "invalid_file"),
        ("profiles: [", "invalid_yaml"),
        (text + "profiles: {}\n", "invalid_yaml"),
        ("profiles: &a [*a]", "invalid_yaml"),
        ((EXAMPLES / "meeting/alice/policy.yaml").read_text("utf8"), "example_address"),
        (text.replace("agent: alice-agent", "agent: bob-agent"), "wrong_owner"),
        (text.replace("other/jiuwen@example.org", "other/jiuwen@foreign.org"), "invalid_visitor"),
        (text.replace("other/jiuwen@", "alice-agent/jiuwen@"), "invalid_visitor"),
        (text.replace("to: other\n", "to: '*'\n"), "invalid_target"),
        (text.replace("max_children: 0", "max_children: 1"), "unsupported_grants"),
        (text.replace("resources: {}", "resources: {read: ['*']}"), "unsupported_grants"),
        (text.replace("profiles:", "profiles:\n  another: {}"), "single_profile"),
    ]
    for policy, reason in bad:
        response = await rpc("opa.session.workspace", action="preview", policy=policy, **fields)
        assert not response["ok"] and response["payload"] == {"reason": reason}
    response = await rpc("opa.session.workspace", action="preview", policy=text, **dict(fields, card=""))
    assert not response["ok"]
    assert not web.status()["workspaceBound"] and not (tmp_path / "folders").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["setup"], indirect=True)
async def test_workspace_file_picker_in_sandboxed_chrome(browser, tmp_path):
    """Run the actual frame and Web bridge against the isolated local handlers."""
    import os
    from hashlib import sha256
    from secrets import token_urlsafe
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    pw = pytest.importorskip("playwright.async_api")
    assets = Path(personal_login.__file__).parents[1] / "owner_ui"
    prefix = "/api/application-plugins/opa-ui/assets/"
    key = token_urlsafe(32)
    frame_hash = sha256(key.encode()).hexdigest()
    app = web.Application()

    async def shell(request):
        html = (f'<script src="/bridge.js" data-frame-hash="{frame_hash}"></script>'
                f'<iframe title="OPA" sandbox="allow-scripts allow-forms" src="{prefix}index.html"></iframe>')
        return web.Response(text=html, content_type="text/html")

    async def frame(request):
        html = (assets / "index.html").read_text("utf8").replace("__OPA_FRAME_KEY__", key)
        return web.Response(text=html, content_type="text/html")

    async def socket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            call = msg.json()
            answer = await browser.rpc(call["method"], **call["params"])
            await ws.send_json(dict(type="res", id=call["id"], **answer))
        return ws

    async def bridge(request):
        return web.FileResponse(assets / "owner-bridge.js")

    app.router.add_get("/", shell)
    app.router.add_get("/ws", socket)
    app.router.add_get("/bridge.js", bridge)
    app.router.add_get(prefix + "index.html", frame)
    app.router.add_static(prefix, assets)
    async with TestServer(app, host="127.0.0.1") as server, pw.async_playwright() as driver:
        chrome = await driver.chromium.launch(executable_path=os.getenv("OPA_TEST_CHROME"), headless=True)
        try:
            page = await chrome.new_page()
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            await page.goto(str(server.make_url("/")))
            ui = page.frame_locator("iframe")

            async def login(user="alice"):
                await ui.locator("#username").fill(user)
                await ui.locator("#loginPassword").fill("dummy")
                await ui.locator("#login").click()

            async def configure(user):
                await ui.locator("#chooseWorkspace").click()
                await ui.locator("#workspaceChoice").select_option("meeting/bob")
                await ui.locator("#workspaceCard").select_option(user + "-card")

            async def switch_to(user):
                await ui.locator("#switch").click()
                await ui.locator("#confirm").click()
                await login(user)

            await login()
            await configure("alice")
            picker = ui.locator("#workspacePolicy")
            assert await ui.locator("#workspaceForm input").count() == 1
            await picker.set_input_files(EXAMPLES / "meeting/bob/policy.yaml")
            await ui.locator("#previewWorkspace").click()
            await pw.expect(ui.locator("#workspaceResult")).to_contain_text("示例地址")
            path = tmp_path / "personal.yml"
            path.write_text(personal_policy(), encoding="utf8")
            await picker.set_input_files(path)
            await ui.locator("#previewWorkspace").click()
            summary = ui.locator("#workspaceSummary")
            for value in ("meeting-secretary", "other/jiuwen@example.org", "peer card", "内部密钥"):
                await pw.expect(summary).to_contain_text(value)
            await switch_to("bob")
            await configure("bob")
            await pw.expect(picker).to_have_value("")
            await pw.expect(ui.locator("#workspaceDetails")).to_have_text("")
            await pw.expect(ui.locator("#bindWorkspace")).to_be_hidden()
            await picker.set_input_files(path)
            await ui.locator("#previewWorkspace").click()
            await pw.expect(ui.locator("#workspaceResult")).to_contain_text("send.agent")
            await switch_to("alice")
            await configure("alice")
            await picker.set_input_files(path)
            await ui.locator("#workspaceCard").select_option(label="仅本人使用，不启用接待策略")
            await pw.expect(picker).to_be_hidden()
            await pw.expect(picker).to_have_value("")
            await pw.expect(ui.locator("#bindWorkspace")).to_be_hidden()
            await ui.locator("#previewWorkspace").click()
            await pw.expect(summary).to_contain_text("仅本人使用，无需上传权限文件")
            await pw.expect(summary).not_to_contain_text("meeting-secretary")
            await ui.locator("#workspaceCard").select_option("alice-card")
            await pw.expect(ui.locator("#bindWorkspace")).to_be_hidden()
            await picker.set_input_files(path)
            await ui.locator("#previewWorkspace").click()
            await pw.expect(summary).to_contain_text("已有任务和审批不会获得新权限")
            before = list(browser.logins)
            await ui.locator("#bindWorkspace").click()
            await pw.expect(ui.locator("#workspaceResult")).to_contain_text("已绑定个人副本")
            await pw.expect(ui.locator("#workspaceResult")).to_contain_text("接待策略已启用")
            await pw.expect(ui.locator("#profiles")).to_contain_text("接待策略已启用")
            assert browser.logins == before
            await ui.locator('[data-tab="calendar"]').click()
            await pw.expect(ui.locator("#summary")).to_contain_text("本月 0 项")
            await ui.locator('[data-tab="account"]').click()
            await ui.locator("#askResetWorkspace").click()
            await ui.locator("#cancelResetWorkspace").click()
            assert browser.web.status()["workspaceBound"]
            await ui.locator("#askResetWorkspace").click()
            await ui.locator("#confirmResetWorkspace").click()
            await pw.expect(ui.locator("#workspaceResult")).to_contain_text("原文件已保留")
            await pw.expect(ui.locator("#askResetWorkspace")).to_be_hidden()
            await configure("alice")
            assert not browser.web.status()["workspaceBound"]
            assert not errors
        finally:
            await chrome.close()


@pytest.mark.asyncio
async def test_binding_must_heartbeat_before_user_query(browser):
    await browser.web.login("alice", "dummy", browser.peer)
    assert browser.web.status()["agentOnline"]
    assert browser.calls[:4] == [("CreateSession", None), ("ReportHeartbeat", None),
                                 ("Query", "user"), ("Query", "agent")]
    assert await browser.web.logout()
    assert browser.calls[-1] == ("CloseSession", None)


@pytest.mark.asyncio
async def test_one_runtime_switch_and_personal_resources(browser):
    web, rpc = browser.web, browser.rpc
    assert not browser.logins and not web.current
    await web.login("alice", "dummy", browser.peer)
    first = web.current
    assert type(first) is OPARuntime and first.bridge.service is first.service.core
    assert first.registry_transport is first.service.core.transport
    assert first.work and "contract_version" not in first.config
    assert first.config["personal_web"] and "service_config" not in first.config
    status = web.status()
    assert status["userRevision"] == "v1" and status["policyConfigured"]
    old = status["epoch"]
    calendar = dict(view="calendar", month="2026-12")
    assert (await rpc("opa.session.view", epoch=old, **calendar))["payload"] == {"configured": False}
    p = first.connection.active.principal
    folder = EXAMPLES / "meeting/alice/workspace"
    workspace.publish(p, folder, expected=workspace.digest(workspace.inspect_folder(folder)))
    assert (await rpc("opa.session.view", epoch=old, **calendar))["payload"]["events"] == []
    assert (await rpc("opa.owner.snapshot", epoch=old))["ok"]
    assert (await rpc("opa.owner.receptions", epoch=old))["ok"]
    assert web.status()["workspaceBound"]
    captured = []
    async def stream(ctx, env, verify):
        verify()
        captured.append(ctx)
        yield "ok"
    first.hook.stream = stream
    env = NS(session_id="alice-sid", params=dict(project_id="alice-project"), user_id="local")
    assert [v async for v in web.stream(web.client, env)] == ["ok"]
    assert {"workspace_read", "workspace_tool"} <= set(captured[0].options["tools"])
    assert "meeting-owner" in captured[0].options["catalog"]["resources"]
    assert "meeting-secretary" not in captured[0].options["catalog"]["resources"]
    assert (await rpc("opa.session.recover", action="logout", epoch=old))["payload"]["logoutConfirmed"]
    assert not first.service.running and not first.monitor
    assert web.restricted(env)
    assert (await rpc("opa.session.recover", username="bob", password="dummy", epoch=web.epoch))["ok"]
    assert web.restricted(env)
    assert not (await rpc("opa.session.view", epoch=old, **calendar))["ok"]
    assert not (await rpc("opa.owner.action", epoch=old, interaction_id="x", decision="approve"))["ok"]
    assert not (await rpc("opa.session.recover", epoch=old, action="logout"))["ok"]
    assert not web.status()["workspaceBound"] and not web.status()["policyConfigured"]
    assert not (await rpc("opa.session.view", epoch=web.epoch, **calendar))["payload"]["configured"]
    assert first.state.path != web.current.state.path
    await web.logout()
    await web.login("alice", "dummy", browser.peer)
    assert web.epoch != old and web.status()["workspaceBound"] and not web.restricted(env)
    assert web.current.state.path == first.state.path
    await web.logout()
    browser.versions["alice"] = "recreated"
    await web.login("alice", "dummy", browser.peer)
    assert web.restricted(env) and not web.status()["workspaceBound"] and not web.status()["policyConfigured"]
    assert browser.logins == ["alice", "bob", "alice", "alice"]


@pytest.mark.asyncio
async def test_discovery_proof_race_cannot_activate(browser, monkeypatch):
    monkeypatch.setattr(personal_login, "discover",
                        AsyncMock(return_value=("alice/alice-agent@example.org", "old", ["alice-card"])))
    with pytest.raises(PermissionError):
        await browser.web.login("alice", "dummy", browser.peer)
    assert browser.web.current is None
    assert not browser.web.status()["agentOnline"]
    assert browser.calls[-1] == ("CloseSession", None)


@pytest.mark.asyncio
async def test_lost_center_logout_is_locally_final(browser):
    web = browser.web
    await web.login("alice", "dummy", browser.peer)
    web.current.registry_transport.center.sessions[web.agent].close = AsyncMock(return_value=False)
    assert not await web.logout()
    assert not web.current and not web.mapping


@pytest.mark.asyncio
async def test_reconnect_logout_and_delayed_worker_reply(browser):
    @dataclass
    class Reply:
        payload: dict
        ok: bool = True

    web = browser.web
    await web.login("alice", "dummy", browser.peer)
    old, current = web.epoch, web.current
    client = web.client
    active = current.connection.active
    client.opa_connection = (client.target, "gen2")
    assert not web.status()["agentOnline"]
    await current.connection.sync()
    assert current.bridge.connections[web.agent] == client.opa_connection
    with pytest.raises(PermissionError):
        current.connection.verify(active)
    assert web.status()["agentOnline"]
    create = NS(method="session.create")
    web.filter_reply(create, Reply({"session_id": "private"}), old)
    current.sessions.reserve("secretary", "private-project")
    listing = NS(method="session.list")
    result = Reply(dict(sessions=[dict(session_id="private"), dict(session_id="secretary")], total=2))
    assert web.filter_reply(listing, result, old).payload["total"] == 1
    started = asyncio.Event()

    async def stream(ctx, env, verify):
        started.set()
        await asyncio.Event().wait()
        yield "late"
    current.hook.stream = stream

    async def chat():
        env = NS(session_id="live-chat", params={}, user_id="local")
        return [v async for v in web.stream(client, env)]
    task = asyncio.create_task(chat())
    await asyncio.wait_for(started.wait(), 2)
    await web.logout()
    assert task.cancelled() and not web.inflight and not current.bridge.connections
    await web.login("bob", "dummy", browser.peer)
    with pytest.raises(PermissionError):
        web.filter_reply(listing, result, old)
    assert web.filter_reply(listing, result, web.epoch).payload == dict(sessions=[], total=0)
    assert web.restricted(NS(session_id=None, params={"project_id": "private-project"}))


@pytest.mark.asyncio
async def test_account_change_drops_late_push_and_reserves_late_create(browser):
    from opa_gateway_plugins.native_gateway.client import OwnerClient

    web = browser.web
    await web.login("alice", "dummy", browser.peer)
    epoch, owner = web.epoch, web.owner_key
    client = OwnerClient(NS(runtime=web))
    push = AsyncMock()
    client.set_server_push_handler(push)
    web.ownership.permits(["alice-session"], owner, claim=True)
    frame = dict(metadata={"event": {"session_id": "alice-session"}})
    await client.push(frame)
    push.assert_awaited_once_with(frame)
    push.reset_mock()
    await web.logout()
    await client.push(frame)
    await web.login("bob", "dummy", browser.peer)
    await client.push(frame)
    with pytest.raises(PermissionError):
        web.filter_reply(NS(method="project.create"), NS(ok=True, payload={"project_id": "late"}),
                         epoch, owner=owner)
    await client.push(dict(payload={"project_id": "late"}))
    assert web.restricted(NS(session_id=None, params={"items": [{"projectIds": ["late"]}]}))
    push.assert_not_awaited()
    await client.push({"event": "ready"})
    push.assert_awaited_once_with({"event": "ready"})


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", ["fixed"], indirect=True)
async def test_fixed_web_owner_uses_same_verified_runtime(browser):
    web = browser.web
    assert web.fixed == "alice"
    assert not web.status()["registrationSupported"]
    with pytest.raises(PermissionError):
        await web.login("bob", "dummy", browser.peer)
    assert not (await browser.rpc("opa.session.recover", password="dummy", epoch="stale"))["ok"]
    assert (await browser.rpc("opa.session.recover", password="dummy", epoch=web.epoch))["ok"]
    assert type(web.current) is OPARuntime
    assert web.status()["account"] == "alice"
    assert not (await browser.rpc("opa.session.recover", username="bob", password="dummy"))["ok"]


@pytest.mark.asyncio
async def test_center_routes_and_card_identity(browser):
    web = browser.web
    await web.login("alice", "dummy", browser.peer)
    directory = web.current.service.directory
    center = directory.center
    card = "项目协调"
    address = "bob/bob-agent@example.org"
    profile = center.codec.remember(card)
    target = {"to": address, "profile_id": profile}
    row = dict(agent_id=address, name="bob", profile_id=profile, display_name="协调", description="安排", skills=[])
    center.resolve = AsyncMock(return_value=row)
    policies = web.current.hook.policies
    rules = [dict(to="bob-agent", card=card, scope="仅协调时间")]
    assert not policies.matching_scopes(rules, target)
    await policies.resolve_owner_target(rules, dict(to="other/other-agent@example.org", profile_id=profile))
    center.resolve.assert_not_awaited()
    await policies.resolve_owner_target(rules, target)
    await directory.resolve_target(target)
    center.resolve.assert_awaited_once_with(directory.local, address, True, profile)
    assert policies.matching_scopes(rules, target) == ["仅协调时间"]
    assert not policies.matching_scopes([dict(rules[0], card="协调")], target)
    assert directory.route(target) == (address, profile)
    assert center.codec.name(profile) == card and profile != card
    found = directory.result("opa_find", dict(cards=[row]))
    assert found["cards"] == [row]
    assert directory.policy_target("bob-agent", card) == target
    assert directory.policy_target("bob-agent", "协调") is None
    with pytest.raises(PermissionError):
        directory.learn("other/bob-agent@example.org", profile)


@pytest.mark.asyncio
async def test_personal_web_preserves_external_calendar_provider(browser, tmp_path, monkeypatch):
    from opa_gateway_plugins import calendars
    monkeypatch.delenv("OPA_WORKSPACE_HOME")
    table = tmp_path / "calendar.json"
    table.write_text(json.dumps({"alice/alice-agent@example.org": dict(
        revision="v1", provider="vendor", connection="calendar-ref")}))
    monkeypatch.setenv("OPA_CALENDAR_BINDINGS", str(table))
    seen = []

    def provider(who, connection):
        seen.append((who.address, who.revision, connection))
        return NS(capabilities=frozenset({"month"}), month=AsyncMock(return_value=[]))
    monkeypatch.setattr(calendars, "entry_points", lambda **kw: [NS(load=lambda: provider)])
    web = browser.web
    await web.login("alice", "dummy", browser.peer)
    data = await browser.rpc("opa.session.view", epoch=web.epoch, view="calendar", month="2026-12")
    assert data["payload"] == dict(configured=True, provider="vendor", events=[])
    await web.logout()
    await web.login("bob", "dummy", browser.peer)
    data = await browser.rpc("opa.session.view", epoch=web.epoch, view="calendar", month="2026-12")
    assert data["payload"] == {"configured": False}
    assert seen == [("alice/alice-agent@example.org", "v1", "calendar-ref")]
