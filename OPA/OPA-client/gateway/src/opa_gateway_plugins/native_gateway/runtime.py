"""Composition and lifecycle for the optional Gateway OPA subsystem."""

import asyncio
from contextlib import aclosing
from dataclasses import asdict, astuple
from importlib import import_module
import json
import logging
import time
import os
from pathlib import Path
import ssl

from .sessions import register_binding
from ..collaboration import contracts as api, uses_work_plugin
from ..collaboration.connection import Connection
from ..collaboration.bindings import digest

log = logging.getLogger(__name__)


def provider(path):
    module, name = path.split(":")
    return getattr(import_module(module), name)


class OPARuntime:
    def __init__(self, config, factory=None, isolation=None, *, peer_factory=None):
        self.peer_factory = peer_factory
        self.config = config
        self.view = self.bridge = self.registry_transport = None
        self.messaging = None
        self.registry_credentials = None
        self.service = None
        self.http = None
        self.binding = None
        self.lease_heartbeat = None
        self.tui = False
        self.work = uses_work_plugin(config)
        self.monitor = self.client = None
        self.factory, self.isolation = factory, isolation
        if self.work:
            self._check_work(config)

    def _check_work(self, settings):
        from ..collaboration.extended.web import OwnerWeb

        owner = settings.get("owner") or {}
        self.mapping = dict(owner.get("identity_mapping", {}))
        if (len(self.mapping) != 1 or owner.get("mode") != "authenticated"
                or not all(self.mapping) or not all(self.mapping.values())):
            raise ValueError("Work requires one authenticated Web owner")
        self.web = OwnerWeb(self)
        self.ending = asyncio.Lock()

    def _configure_work(self, service_config):
        from ..collaboration.bindings import Bindings
        from ..collaboration.policy import Policies
        from ..collaboration.store import Store, client_state_dir

        self.service_config = service_config
        self.policies = Policies(self.service_config, self.config["policy_file"])
        self.store = Store(client_state_dir(self.service_config["state_directory"]))
        self.bindings = Bindings()
        if not self.factory:
            self.factory = provider(self.config["service_factory"])
        if not self.isolation:
            self.isolation = provider(self.config["verify_isolation"])

    async def configure(self, *, enqueue_message, storage_scope=None):
        config = self.config
        self.mode = config.get("mode", "legacy")
        if self.mode not in ("legacy", "collaboration") or "v2_compat" in config:
            raise ValueError("Use explicit legacy or collaboration mode")
        if self.mode == "legacy" and "collaboration" in config:
            raise ValueError("Collaboration settings require mode=collaboration")
        # Existing fixed-target deployments supply their trusted Service adapter directly.
        if self.work and not config.get("personal_web"):
            self._configure_work(config["service_config"])
            return
        owner = config["owner"]
        if owner.get("enabled") is not True or owner.get("mode") != "authenticated":
            raise ValueError("Native OPA requires authenticated Web owners")
        mapping = dict(owner["identity_mapping"])
        self.mapping = mapping
        self.tui = "tui" in owner.get("channels", ["web"]) and bool(config["accounts"].get("tui"))
        if "web" not in owner.get("channels", ["web"]):
            raise ValueError("Native OPA requires the Web channel")
        send = config["send"]
        if not mapping or any(not uid or uid == "tui" or not config["accounts"].get(account)
                              or account not in send["local_accounts"]
                              or send["identities"].get(account) != account
                              or send["identities"].get(uid, account) != account
                              for uid, account in mapping.items()):
            raise ValueError("Invalid OPA owner mapping")

        if (self.mode == "collaboration" and config.get("test_fixtures")
                and not config["organization_center_url"].startswith("http://127.0.0.1:")):
            raise ValueError("Collaboration fixtures require a loopback directory")
        if self.mode == "collaboration" and not config.get("test_fixtures"):
            from opa_service.core.assembly import build_transport
            from .storage import state_store

            direct = "peer_binding" in config
            if (direct != (self.peer_factory is not None) or direct == bool(send.get("relay_url"))
                    or direct and ("relay" in config or "peer_channel" in config)):
                raise ValueError("Choose a bound direct peer or a Relay")
            managed = config.get("managed_bindings") or {}
            if (config.get("registry_protocol", "jsonrpc") != "jsonrpc" or len(managed) != 1
                    or set(managed) != set(send["local_accounts"])):
                raise ValueError("Collaboration requires one managed account, JSON-RPC and a transport")
            account, = managed
            binding = managed[account]
            if send.get("node") != f"gateway-{account}" or not binding.get("agent"):
                raise ValueError("Expected gateway-<account> and a configured Agent")
            organization = binding["organization"]
            agent = f"{account}/{binding['agent']}@{organization}"
            transport_settings = dict(
                organization=organization, gateway_id=send["node"], agents=[agent],
                center=dict(base_url=config["organization_center_url"],
                            server_ca_file=config.get("organization_center_ca_file")),
            )
            if direct:
                transport_settings["peer_binding"] = config["peer_binding"]
            else:
                transport_settings["relay"] = dict(url=send["relay_url"], server_ca_file=send.get("relay_ca_file"))
            self.registry_transport = build_transport(transport_settings, peer_factory=self.peer_factory)
            self.state = state_store(storage_scope) if storage_scope else state_store()
            if self.work:
                from .personal import configure_personal
                self._configure_work(configure_personal(self, agent))
            return

        import httpx

        from opa_service.directory import OrganizationDirectory
        from opa_service.messaging import OPAMessaging
        from opa_service.transport import transport_config

        from .storage import registry_credentials, state_store

        tls = ssl.create_default_context(cafile=config.get("organization_center_ca_file"))
        self.http = httpx.AsyncClient(timeout=10, trust_env=False, verify=tls)
        try:
            directory = OrganizationDirectory(config["organization_center_url"], self.http, allow_loopback_http=True)
            state = state_store()
            self.registry_credentials = registry_credentials()
            self.state = state
            delivery = None
            if self.mode == "legacy":
                from opa_service.legacy import LegacyOPAService
                from .delivery import AgentDelivery
                from .local_fixture import MeetingFixture

                fixture = MeetingFixture(enabled=config.get("test_fixtures") is True)
                self.service = LegacyOPAService(directory, fixture, state_store=state,
                                                registry_credentials=self.registry_credentials)
                state.recover()
                delivery = AgentDelivery(None, enqueue_message, self.service)
            direct = "peer_binding" in config
            if (direct != (self.peer_factory is not None) or direct == bool(send.get("relay_url"))
                    or direct and ("relay" in config or "peer_channel" in config)):
                raise ValueError("Choose a bound direct peer or a Relay")
            managed = config.get("managed_bindings") or {}
            from .binding import ManagedBinding, binding_ready
            from .signing_keys import SigningKeys
            from agent_gateway.common.paths import get_profile_data_dir
            node = send.get("node", "local")
            if "signing_keys" in send:
                raise ValueError("OPA send.signing_keys was removed; configure managed_bindings")
            local_accounts = send.get("local_accounts") or ()
            signer = None
            if managed:
                from opa_service.lease_heartbeat import LeaseHeartbeat
                if not managed.keys() <= set(local_accounts):
                    raise ValueError("Managed OPA bindings require local accounts")
                issuer = config["organization_center_url"].rstrip("/")
                fixture_keys = config.get("test_fixtures") is True and issuer.startswith("http://127.0.0.1:")
                if not fixture_keys and not issuer.startswith("https://"):
                    raise ValueError("Managed OPA binding requires an HTTPS registry")
                keys = SigningKeys(get_profile_data_dir() / "opa" / "signing.sqlite3")
                def signer(account, data):
                    if account in managed:
                        return keys.sign((issuer, managed[account]["organization"], account), data,
                                         credentials=None if fixture_keys else self.registry_credentials)
                    raise KeyError("No managed OPA binding for account")
                if not fixture_keys:
                    self.binding = ManagedBinding(issuer, self.http, directory, keys, self.registry_credentials,
                                                  managed)
                    self.lease_heartbeat = LeaseHeartbeat(
                        issuer, self.http, self.registry_credentials, managed, public_key=keys.public_key,
                        readiness=binding_ready,
                        interfaces=self.binding.interfaces if send.get("relay_url") else None,
                    )
            self.messaging = OPAMessaging(
                directory, delivery,
                node=node,
                identities=dict(send.get("identities") or {}),
                local_accounts=local_accounts,
                signing_keys={},
                peers=send.get("peers") or {},
                state_store=state,
                transport_config=transport_config(node, send),
                **({"signer": signer, "signing_accounts": managed} if signer is not None else {}),
            )
            relay = self.messaging.transport.relay
            if relay is not None and self.binding is not None:
                self.binding.relay = relay
                relay.on_connect = self.binding.refresh_relay
            self.messaging.identities.update(mapping)
        except BaseException:
            await self.close()
            raise

    def restricted(self, env):
        """Keep owner RPCs, including direct session mutations, out of secretary histories."""
        if self.work:
            return self._restricted_work(env)
        if not self.bridge:
            return False
        return any(self.service.db.get("native_id", sid) for sid in self.session_ids(env))

    @staticmethod
    def session_ids(env):
        candidates = [env.session_id]
        for name, value in (env.params or {}).items():
            if name.endswith(("session_id", "session_ids", "sessionId", "sessionIds")):
                candidates.extend(value if isinstance(value, list) else [value])
        return (sid for sid in candidates if isinstance(sid, str) and sid)

    def _bind_work(self, client):
        from ..collaboration.bridge import OPAHook
        from ..collaboration.extended.actions import Actions
        from ..collaboration.session_runtime import SessionRuntime

        self.client = client
        self.hook = OPAHook(self.store, self.policies, self.bindings, client)
        self.sessions = SessionRuntime(self.hook, lambda c: self.connection.verify(c), self.isolation,
                                       lambda: self.connection.active)
        self.service = self.factory(config=self.service_config, session_runtime=self.sessions,
                                    notifier=self.web.notify)
        self.policies.directory = getattr(self.service, "directory", None)
        self.hook.actions = Actions(self.service.dispatch, self.hook, self.web.notify)
        self.connection = Connection(self.service, client, self.config["agent"],
                                     next(iter(self.mapping.values())), self.service_config["organization"])

    def bind_gateway(self, client, options, *, work_host=None):
        from opa_gateway_plugins.gateway import GatewayBridge

        tui = self.config["send"]["identities"].get("tui") if self.tui else None
        self.bridge = GatewayBridge(client, self.messaging, self.state, self.config["managed_bindings"],
                                    self.mapping, tui, options, None, registry_transport=self.registry_transport,
                                    work_host=work_host)

    def bind_client(self, client):
        if self.work:
            self._bind_work(client)
            return
        if self.mode == "collaboration":
            self.bind_gateway(client, self.config.get("collaboration", {}))
            self.service = self.bridge.service
            self._native_stream = self.bridge.stream
            return
        from opa_gateway_plugins.native_gateway.web_secretary import WebSecretaryView
        from opa_gateway_plugins.e2a import LegacyOPAStream
        from .tool_errors import classify_tool_error

        delivery = self.messaging.delivery
        delivery.agent_client = delivery.secretary_client = client
        self.service.messaging = self.messaging
        self.view = WebSecretaryView(self.state, self.messaging, self.mapping)
        self._native_stream = LegacyOPAStream(self.service, self.config["accounts"], classify_error=classify_tool_error,
                                      web_accounts=self.mapping, owner_turn=delivery.owner_turn).stream

    def register_web(self, channel):
        if self.work:
            return self._register_work(channel)
        from opa_gateway_plugins.native_gateway.web_workbench import register_workbench
        from .web import register_web_confirmations

        if self.bridge:
            self.bridge.register_web(channel)
        else:
            register_workbench(self.service, channel, self.mapping)
        if not self.bridge and self.config.get("confirmation"):
            register_web_confirmations(self.service, channel, self.config["confirmation"], self.mapping)
        if not self.registry_transport and self.config.get("registry_signing_public_key"):
            register_binding(channel, self, managed_binding=self.binding, settings=self.config)

    async def start(self):
        if self.work:
            if not self.monitor:
                await self.service.start()
                self.monitor = asyncio.create_task(self._monitor())
            return
        if self.registry_transport:
            from opa_service import Context

            password = os.environ.pop("OPA_INSTANCE_PASSWORD", None)
            web_login = (os.environ.pop("OPA_LOCAL_WEB_LOGIN", None) == "1"
                         and os.environ.get("OPA_LOCAL_ACCOUNT") in self.config["managed_bindings"])
            if not web_login and not password:
                raise ValueError("Missing registry password")
            account, = self.config["managed_bindings"]
            center = self.registry_transport.center
            agent = center.accounts[account]
            await self.service.start()
            try:
                # A pending Registry login lasts only 120 seconds. Cold Worker startup
                # and Relay reconnect must not use up this activation window.
                client = self.bridge.clients[agent]
                async with asyncio.timeout(150):
                    if agent in self.bridge.endpoints and not client.server_ready:
                        await client.connect(self.bridge.endpoints[agent])
                    while not client.opa_connection or not self.registry_transport.ready:
                        await asyncio.sleep(0.2)
                if not web_login:
                    await self.service.dispatch(dict(type="login", credentials=dict(username=account, password=password)),
                                                Context("login", connection=client.opa_connection[1]))
                await self.bridge.start()
                if not web_login and self.config.get("acceptance_ready"):
                    async with asyncio.timeout(20):
                        while not center.keys[agent]:
                            await asyncio.sleep(0.2)
                        card = await center.resolve(agent, agent, True)
                        if card["gateway_id"] != center.route:
                            raise RuntimeError("Registry published another route")
                        self._ready(f"{center.route}/{account}/gateway-{account}")
            except BaseException:
                await self.bridge.stop()
                raise
        elif self.bridge:
            await self.bridge.start()
        elif self.messaging is not None:
            await self.messaging.start()
        if self.lease_heartbeat is not None:
            self.lease_heartbeat.start()

    @staticmethod
    def _ready(tenant):
        path = Path(os.environ["AGENT_GATEWAY_CONFIG_DIR"]) / "opa-ready"
        path.with_suffix(".tmp").write_text(tenant, encoding="utf-8")
        path.with_suffix(".tmp").replace(path)

    async def close(self):
        try:
            if self.work:
                if self.monitor:
                    self.monitor.cancel()
                    await asyncio.gather(self.monitor, return_exceptions=True)
                    self.monitor = None
                if self.service:
                    self.connection.active = None
                    work = list(self.sessions.running.values())
                    for task in work:
                        task.cancel()
                    await asyncio.gather(*work, return_exceptions=True)
                    await self.service.stop()
                return
            if self.lease_heartbeat is not None:
                await self.lease_heartbeat.close()
            if self.bridge:
                await self.bridge.stop()
            else:
                if self.messaging is not None:
                    await self.messaging.stop()
                if self.service is not None:
                    await self.service.stop_incoming_tasks()
        finally:
            if self.http is not None:
                await self.http.aclose()

    def attach_transport(self, client):
        # Web registration and initial socket connection can occur in either order.
        if self.work and self.service is not None:
            self.client = self.hook.client = self.connection.client = client
            if self.bridge:
                self.bridge.client = client
                self.bridge.clients[self.service.address] = client

    async def _monitor(self):
        while True:
            await asyncio.sleep(0.75)
            try:
                old = self.connection.active
                await self.connection.sync()
                if self.connection.active and old != self.connection.active:
                    await self.web.notify(self.connection.active.principal)
                if self.connection.active:
                    await self._flush_session_ends()
            except Exception as exc:
                self.connection.active = None
                log.warning("OPA activation check failed (%s)", type(exc).__name__)

    def session_end_context(self, env, sid):
        """Capture the verified owner before awaiting the host deletion."""
        active = self.connection.active
        if active:
            self.connection.verify(active)
            principal = active.principal
        else:
            row = self.store.one("SELECT principal FROM owner_principals WHERE sid=?", sid)
            if row is None:
                raise PermissionError("no verified owner for session")
            principal = api.Principal(**json.loads(row[0]))
        if (not sid or self.store.is_secretary(sid)
                or self.mapping.get(env.user_id) != principal.username):
            raise PermissionError("invalid owner session end")
        return principal

    async def session_ended(self, env, sid, *, principal=None):
        """Called only after an authenticated owner deletion succeeds on the host."""
        principal = principal or self.session_end_context(env, sid)
        if (not sid or self.store.is_secretary(sid) or
                (principal.org, principal.agent, principal.username) !=
                (self.service_config["organization"], self.config["agent"], self.mapping.get(env.user_id))):
            raise PermissionError("invalid owner session end")
        principal = digest(astuple(principal))
        with self.store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO ended_sessions(sid,principal) VALUES (?,?)", (sid, principal))
            if db.execute("SELECT principal FROM ended_sessions WHERE sid=?", (sid,)).fetchone()[0] != principal:
                raise PermissionError("session end owner changed")
        if self.connection.active:
            await self._flush_session_ends()
        return {"closed": bool(self.store.one("SELECT confirmed FROM ended_sessions WHERE sid=?", sid)[0])}

    async def _flush_session_ends(self):
        from ..collaboration.contracts import SessionEndContext

        # Persist host-confirmed deletion across disconnects. Core retries its original close IDs.
        if self.ending.locked():
            return
        async with self.ending:
            active = self.connection.active
            self.connection.verify(active)
            principal = digest(astuple(active.principal))
            with self.store.transaction() as db:
                row = db.execute("SELECT sid FROM ended_sessions WHERE principal=? AND confirmed=0 ORDER BY attempted LIMIT 1",
                                 (principal,)).fetchone()
                if row is not None:
                    db.execute("UPDATE ended_sessions SET attempted=? WHERE sid=?", (time.time(), row["sid"]))
            if row is None:
                return
            try:
                async with asyncio.timeout(3):
                    result = await self.service.dispatch({"type": "session_end"},
                        SessionEndContext(connection=active, session_id=row["sid"]))
                self.connection.verify(active)
                if result.get("closed") is True:
                    with self.store.transaction() as db:
                        db.execute("UPDATE ended_sessions SET confirmed=1 WHERE sid=? AND principal=?",
                                   (row["sid"], principal))
            except Exception as exc:
                log.warning("OPA session close pending (%s)", type(exc).__name__)

    def _register_work(self, channel):
        async def rpc(ws, rid, params, session_id, user_id=None):
            uid = getattr(ws, "verified_user_id", None)
            try:
                if (not self.monitor or not uid or uid not in self.mapping or getattr(ws, "closed", False)
                        or getattr(ws, "is_http_outbound", False) or not isinstance(params, dict)):
                    raise PermissionError()
                conn = self.connection
                if set(params) == {"username", "password"} and params["username"] == self.mapping[uid]:
                    if not isinstance(params["password"], str) or not params["password"]:
                        raise ValueError()
                    web_id = getattr(ws, "_jiuwen_ws_id", None)
                    if not web_id:
                        raise PermissionError()
                    await conn.login(str(web_id), params["password"])
                elif (not conn.login_context or not getattr(ws, "_jiuwen_ws_id", None)
                      or conn.login_context.web_connection_id != str(ws._jiuwen_ws_id)):
                    raise PermissionError()
                elif params == {"action": "cancel_pending"}:
                    await conn.cancel()
                elif params == {"action": "get_state"}:
                    await conn.sync()
                else:
                    raise ValueError()
            except Exception as exc:
                code = getattr(exc, "code", None)
                await channel.send_response(ws, rid, ok=False,
                    code=code if code in {"bad_credentials", "no_default"} else "not_permitted",
                    error="OPA login unavailable")
                return
            await channel.send_response(ws, rid, ok=True, payload=dict(state=conn.state, state_version=conn.version))
            if conn.active:
                await self.web.notify(conn.active.principal)

        channel.register_method("opa.login", rpc, local_only=True)
        self.web.register(channel)

    def _restricted_work(self, env):
        p = env.params or {}
        if env.session_id and self.store.is_secretary(env.session_id):
            return True
        for key, value in p.items():
            if not key.endswith(("session_id", "session_ids", "sessionId", "project_id", "project_ids")):
                continue
            for candidate in value if isinstance(value, list) else [value]:
                if isinstance(candidate, str) and self.store.one(
                        "SELECT 1 FROM sessions WHERE sid=? OR project=?", candidate, candidate):
                    return True
        return False

    async def stream(self, client, env):
        if not self.work:
            async with aclosing(self._native_stream(client, env)) as chunks:
                async for chunk in chunks:
                    yield chunk
            return
        from ..collaboration.bridge import Execution
        from ..collaboration.extended.actions import scope_for
        from ..workspace import attach

        if self.restricted(env):
            raise PermissionError("secretary is not an owner")
        if self.store.one("SELECT 1 FROM ended_sessions WHERE sid=?", env.session_id):
            raise PermissionError("owner session ended")
        if self.connection.state != "active":
            if any(p.startswith("opa-") for p in (env.params or {}).get("plugin_names", [])):
                raise PermissionError("OPA not activated")
            async with aclosing(client.send_request_stream(env)) as stream:
                async for chunk in stream:
                    yield chunk
            return
        active = self.connection.active
        self.connection.verify(active)
        if self.mapping.get(env.user_id) != active.principal.username or client is not self.client:
            raise PermissionError("unverified owner")
        identity = digest(astuple(active.principal))
        self.store.owner(env.session_id, identity)
        with self.store.transaction() as db:
            db.execute("INSERT OR REPLACE INTO owner_principals VALUES (?,?)",
                       (env.session_id, json.dumps(asdict(active.principal))))
        options = attach(scope_for(self.policies._read(), owner_agent=active.principal.agent), active.principal)
        identity = digest(identity, options)
        ctx = Execution(active, env.session_id, identity, self.connection.session.session_expires_at.timestamp(),
                        options=options)

        def verify():
            self.connection.verify(active)
            if attach(scope_for(self.policies._read(), owner_agent=active.principal.agent), active.principal) != options:
                raise PermissionError("policy changed")

        async with aclosing(self.hook.stream(ctx, env, verify)) as stream:
            async for chunk in stream:
                yield chunk
