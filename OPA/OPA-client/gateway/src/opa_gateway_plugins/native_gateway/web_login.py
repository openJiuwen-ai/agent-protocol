"""One authorized local browser, with a replaceable OPA collaboration session."""
import asyncio
from contextlib import aclosing
import re
from uuid import uuid4

import httpx
from opa_service import Context
from opa_service.core.center import gateway_tls, identity
from opa_service.core.registry import RegistrySession

from .owner_views import owner_view
from .runtime import OPARuntime


async def create_account(config, username, password, agent, profile, visible):
    """Anonymous Create has no retry receipt. Never forward a session or retry a write."""
    tls = gateway_tls(ca=config["organization_center_ca_file"])
    async with httpx.AsyncClient(verify=tls, trust_env=False, timeout=12) as client:
        center = RegistrySession(client, config["organization_center_url"], config["send"]["relay_url"],
                                 username, None, None)
        request_id = uuid4().hex
        data = dict(username=username, password=password,
                    agent=dict(name=agent, profile=dict(name=profile, visible=visible)))
        request = httpx.Request("POST", center.endpoint, json=dict(
            jsonrpc="2.0", id=request_id, method="Create", params=dict(resource="user", data=data)))
        response = await client.send(request, follow_redirects=False)
        response.raise_for_status()
        packet = response.json()
    if packet.get("id") != request_id or packet.get("jsonrpc") != "2.0":
        return "unknown"
    if set(packet) == {"jsonrpc", "id", "error"}:
        code = packet["error"]["data"]["errorCode"]
        return {"ALREADY_EXISTS": "taken", "INVALID_PARAMS": "invalid",
                "FORBIDDEN": "closed", "RATE_LIMITED": "limited"}.get(code, "unknown")
    if set(packet) == {"jsonrpc", "id", "result"} and packet["result"].get("username") == username:
        return "created"
    return "unknown"


async def discover(config, username, password):
    """Read only this user's default Agent and public enabled cards. Never change bindings."""
    tls = gateway_tls(ca=config["organization_center_ca_file"])
    async with httpx.AsyncClient(verify=tls, trust_env=False, timeout=10) as client:
        session = RegistrySession(client, config["organization_center_url"], config["send"]["relay_url"],
                                  username, None, None)
        cookies = httpx.Cookies()

        async def query(resource, **filters):
            params = dict(resource=resource, filter=dict(username=username, **filters))
            results = []
            while True:
                page = await session.rpc("Query", params, cookies=cookies)
                if any(row["username"] != username for row in page["items"]):
                    raise PermissionError("unexpected owner")
                results.extend(page["items"])
                if "nextCursor" not in page:
                    return results
                params["cursor"] = page["nextCursor"]

        credentials = dict(username=username, password=password, purpose="management")
        if await session.rpc("CreateSession", credentials, cookies=cookies) != {"purpose": "management"}:
            raise PermissionError("management login required")
        try:
            user, = await query("user")
            name = user["defaultAgent"]
            if not user["enabled"] or not name:
                raise PermissionError("missing default Agent")
            agent, = await query("agent", name=name)
            if agent["name"] != name or agent["route"]:
                raise PermissionError("Agent unavailable or already online")
            address = f"{username}/{name}@{config['organization']}"
            identity(address, config["organization"])
            cards = await query("profile", agent=name)
            if any(card["agent"] != name for card in cards):
                raise PermissionError("unexpected Agent")
            return address, user["userRevision"], [
                c["name"] for c in cards if c.get("visible") is True and c.get("enabled") is True]
        finally:
            if await session.rpc("CloseSession", {}, cookies=cookies) != {"closed": True}:
                raise PermissionError("management logout unconfirmed")


class WebLogin:
    """Keep the native connection and Web RPC registrations alive across account changes."""
    work = False
    tui = False
    view = None
    current = None

    def __init__(self, config, uid):
        self.config = config
        self.uid = uid
        self.lock = asyncio.Lock()
        self.reserved = set()
        self.epoch = uuid4().hex
        self.closed = False

    def bind_client(self, client):
        self.client = client

    async def start(self):
        # No Center, Relay or business identity until a verified owner submits credentials.
        pass

    @property
    def bridge(self):
        return self.current.bridge if self.current else None

    @property
    def mapping(self):
        return self.current.mapping if self.current else {}

    def restricted(self, env):
        # With no account OwnerClient delegates ordinary chat directly to the Worker.
        # Preserve the bridge's signed-out prohibition on explicitly selecting OPA plugins.
        if not self.current and any(isinstance(name, str) and name.startswith("opa-")
                                    for name in ((env.params or {}).get("plugin_names") or [])):
            return True
        return (any(sid in self.reserved for sid in OPARuntime.session_ids(env))
                or bool(self.current and self.current.restricted(env)))

    async def stream(self, client, envelope):
        current = self.current
        if not current:
            raise PermissionError("OPA logged out")
        async with aclosing(current.stream(client, envelope)) as chunks:
            async for chunk in chunks:
                if current is not self.current:
                    raise PermissionError("OPA account changed")
                yield chunk

    def status(self):
        result = dict(webAccountLogin=True, registrationSupported=True, epoch=self.epoch, account=None, agent=None, profiles=[],
                      state="login_required", userOnline=False, agentOnline=False, expiresAt=None)
        if self.current:
            transport = self.current.registry_transport
            center = transport.center
            binding = center.sessions.get(self.agent)
            connection = self.client.opa_connection
            logged_in = bool(binding and not binding.expired)
            active = bool(logged_in and connection and transport.ready and center.is_active(self.agent, connection[1]))
            if logged_in:
                result.update(account=self.mapping[self.uid], agent=self.agent, profiles=self.cards,
                              userOnline=True, agentOnline=active, expiresAt=binding.session_end,
                              state="online" if active else "recovering" if connection and transport.ready else "disconnected")
        return result

    def account(self, username, address, revision):
        domain = self.config["organization"]
        _, name = identity(address, domain)
        settings = dict(self.config, accounts={username: True},
                        managed_bindings={username: dict(organization=domain, agent=name)},
                        owner=dict(enabled=True, mode="authenticated", channels=["web"],
                                   identity_mapping={self.uid: username}),
                        send=dict(self.config["send"], node="gateway-" + username, local_accounts=[username],
                                  identities={username: username}))
        runtime = OPARuntime(settings)
        runtime.user_revision = revision
        return runtime

    async def login(self, username, password, ws):
        address, revision, cards = await discover(self.config, username, password)
        runtime = self.account(username, address, revision)
        settings = runtime.config
        try:
            await runtime.configure(enqueue_message=None, storage_scope=address + "/" + revision)
            transport = runtime.registry_transport
            profiles = {transport.center.codec.remember(card):
                        dict(enabled=True, version="1", generation=0, app_role=False) for card in cards}
            settings["collaboration"] = dict(profiles={address: profiles})
            runtime.bind_client(self.client)
            await runtime.service.start()
            while not self.client.opa_connection or not transport.ready:
                await asyncio.sleep(.2)
            if not self.authorized(ws):
                raise PermissionError()
            await runtime.service.dispatch(dict(type="login", credentials=dict(username=username, password=password)),
                                           Context("login", connection=self.client.opa_connection[1]))
            await runtime.bridge.start()
            if not self.authorized(ws) or self.closed or not runtime.bridge.connection:
                raise PermissionError("owner or Worker unavailable")
        except BaseException:
            await runtime.close()
            raise
        runtime.bridge.web = self.channel
        self.agent, self.cards = address, cards
        self.current = runtime
        self.epoch = uuid4().hex

    async def logout(self):
        runtime = self.current
        if not runtime:
            return True
        self.reserved.update(row["session"] for row in runtime.service.db.rows("native"))
        self.current = None
        self.epoch = uuid4().hex
        runtime.bridge.web = None
        try:
            return await runtime.bridge.logout(self.agent)
        finally:
            await runtime.close()

    async def close(self):
        self.closed = True
        async with self.lock:
            await self.logout()

    def authorized(self, ws):
        return (not self.closed and getattr(ws, "verified_user_id", None) == self.uid
                and not getattr(ws, "is_http_outbound", False) and not getattr(ws, "closed", False))

    def owner(self, ws):
        if self.authorized(ws) and not self.lock.locked() and self.current:
            return self.current.service, self.agent
        return None, None

    async def register(self, ws, req_id, params, session_id, user_id=None):
        reply = self.channel.send_response
        if not self.authorized(ws) or not isinstance(params, dict):
            return await reply(ws, req_id, ok=False, error="forbidden")
        password = params.pop("password", None)
        if (self.lock.locked() or params.get("epoch") != self.epoch or self.status()["userOnline"]
                or set(params) != {"epoch", "username", "agent", "profile", "visible"}):
            return await reply(ws, req_id, ok=False, error="invalid_or_busy")
        username, agent, profile = params["username"], params["agent"], params["profile"]
        if (not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}", username)
                or not isinstance(password, str) or not 0 < len(password) <= 1024
                or not isinstance(agent, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", agent)
                or not isinstance(profile, str) or not 0 < len(profile) <= 128 or profile.strip() != profile
                or not profile.isprintable() or type(params["visible"]) is not bool):
            return await reply(ws, req_id, ok=True, payload={"registration": "invalid"})
        async with self.lock:
            try:
                async with asyncio.timeout(20):
                    outcome = await create_account(self.config, username.lower(), password, agent, profile,
                                                   params["visible"])
            except Exception:
                outcome = "unknown"
            finally:
                password = None
            if outcome in ("created", "unknown"):
                self.epoch = uuid4().hex
            result = dict(registration=outcome, epoch=self.epoch)
            if outcome == "created":
                result["username"] = username.lower()
            await reply(ws, req_id, ok=True, payload=result)

    async def recover(self, ws, req_id, params, session_id, user_id=None):
        reply = self.channel.send_response
        if not self.authorized(ws) or not isinstance(params, dict):
            return await reply(ws, req_id, ok=False, error="forbidden")
        if not params:
            return await reply(ws, req_id, ok=True, payload=self.status())
        logout = params.get("action") == "logout" and set(params) == {"action", "epoch"}
        username = params.get("username")
        password = params.pop("password", None) if not logout else None
        if (self.lock.locked() or params.get("epoch") != self.epoch or not logout and (
                set(params) != {"username", "epoch"} or not isinstance(username, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}", username)
                or not isinstance(password, str) or not 0 < len(password) <= 1024 or self.status()["userOnline"])):
            return await reply(ws, req_id, ok=False, error="invalid_or_busy")
        async with self.lock:
            try:
                if logout:
                    confirmed = await self.logout()
                    payload = dict(self.status(), logoutConfirmed=confirmed)
                else:
                    await self.logout()  # Retire any expired runtime before creating another.
                    async with asyncio.timeout(35):
                        await self.login(username.lower(), password, ws)
                    payload = self.status()
            except Exception:
                return await reply(ws, req_id, ok=False, error="logout_failed" if logout else "login_failed")
            finally:
                password = None
            await reply(ws, req_id, ok=True, payload=payload)

    async def read(self, ws, req_id, params, session_id, user_id=None):
        runtime = self.current
        try:
            if (not self.authorized(ws) or not isinstance(params, dict) or self.lock.locked()
                    or params.get("epoch") != self.epoch or not self.status()["userOnline"]):
                raise PermissionError()
            data = await owner_view(runtime, self.agent, {k: v for k, v in params.items() if k != "epoch"})
            if (runtime is not self.current or not self.authorized(ws) or self.lock.locked()
                    or not self.status()["userOnline"]):
                raise PermissionError()
        except Exception:
            return await self.channel.send_response(ws, req_id, ok=False, error="view_unavailable")
        await self.channel.send_response(ws, req_id, ok=True, payload=data)

    def register_web(self, channel):
        from ..gateway import OwnerWeb
        self.channel = channel
        channel.register_method("opa.session.register", self.register, local_only=True)
        channel.register_method("opa.session.recover", self.recover, local_only=True)
        channel.register_method("opa.session.view", self.read, local_only=True)
        OwnerWeb(None, {}, resolve=self.owner).register_web(channel)
