"""One browser principal, one active verified collaboration Runtime, one RPC registration."""
import asyncio
from contextlib import aclosing, closing
from dataclasses import replace
import sqlite3
from uuid import uuid4

from opa_service.core.center import identity
from opa_tool_common.collaboration.bindings import digest
from ..collaboration import uses_work_plugin
from ..collaboration.contracts import WEB_REQUESTS
from ..workspace import binding, home
from ..workspace.setup import local_copy
from .web_login import WebLogin, discover


class Ownership:
    """Reserve host session and project IDs across logout, process restarts and account recreation."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS owners(id TEXT PRIMARY KEY, owner TEXT)")

    def permits(self, ids, owner, *, claim=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            if claim:
                db.execute("BEGIN IMMEDIATE")
            for item in set(ids):
                if not item:
                    continue
                row = db.execute("SELECT owner FROM owners WHERE id=?", (item,)).fetchone()
                if row and row[0] != owner:
                    if claim:
                        raise PermissionError("host object belongs to another principal")
                    return False
                if claim and not row:
                    db.execute("INSERT INTO owners VALUES(?,?)", (item, owner))
        return True


def object_ids(data):
    """E2A can carry session and project references in nested payloads or metadata."""
    pending = [data]
    while pending:
        row = pending.pop()
        if isinstance(row, list):
            pending.extend(row)
        elif isinstance(row, dict):
            for key, value in row.items():
                if isinstance(key, str) and key.endswith((
                        "session_id", "session_ids", "sessionId", "sessionIds",
                        "project_id", "project_ids", "projectId", "projectIds")):
                    for item in value if isinstance(value, list) else [value]:
                        if isinstance(item, str) and item:
                            yield item
                if isinstance(value, (list, dict)):
                    pending.append(value)


def identifiers(env):
    if isinstance(env.session_id, str) and env.session_id:
        yield env.session_id
    yield from object_ids(env.params)


class PersonalLogin(WebLogin):
    work = True

    def __init__(self, config, uid):
        super().__init__(config, uid)
        if not uses_work_plugin(config) or not config.get("personal_web"):
            raise ValueError("personal Web requires personal_web and Relay")
        self.fixed = None if config.get("web_account_login") else config["owner"]["identity_mapping"][uid]
        self.client = None
        self.owner_key = ""
        self.inflight = set()
        self.retiring = None
        self.workspace_setup = (config.get("workspace_setup") if not self.fixed and not config.get("account_file")
                                else None)

    async def start(self):
        from agent_gateway.auth.session_store import auth_dir
        self.ownership = Ownership(auth_dir() / "opa-ownership.sqlite3")

    def attach_transport(self, client):
        self.client = client
        if self.current:
            self.current.attach_transport(client)

    @property
    def bridge(self):
        # OwnerClient captures this instance before awaiting a host deletion.
        return self.current

    def authorized(self, ws):
        key = getattr(ws, "_jiuwen_ws_id", None)
        return bool(key and self.channel.ws_by_id(key) is ws and super().authorized(ws))

    def status(self):
        result = dict(personalWeb=True, webAccountLogin=not self.fixed, registrationSupported=not self.fixed,
                      epoch=self.epoch, account=self.fixed, agent=None, profiles=[], userRevision=None,
                      state="login_required", userOnline=False, agentOnline=False, expiresAt=None)
        current = self.current
        if current:
            service = current.service
            session = service.transport.center.sessions.get(self.agent)
            if session and not session.expired:
                p = service.expected
                ready = self.ready(current)
                try:
                    plan = binding(p)
                    published = bool(plan)
                except (OSError, ValueError, PermissionError, sqlite3.Error):
                    published = None
                result.update(account=p.username, agent=self.agent, profiles=self.cards, userRevision=p.user_revision,
                              expiresAt=session.session_end, userOnline=True, agentOnline=ready,
                              state="online" if ready else "recovering", workspaceBound=published,
                              policyConfigured=bool(current.service_config["policy_refs"].get(p.agent)))
                if self.workspace_setup and published is False and home() and not result["policyConfigured"]:
                    result["workspaceSetup"] = True
                elif self.workspace_setup and published and local_copy(self.workspace_setup, p, plan):
                    result["workspaceResetVersion"] = plan["version"]
        return result

    @staticmethod
    def ready(runtime):
        active = runtime.connection.active
        return bool(active and runtime.client and runtime.client.opa_connection
                    and runtime.client.opa_connection[1] == active.source.connection_id
                    and runtime.service.lease_ready(active))

    async def login(self, username, password, ws):
        if self.retiring or self.current or (self.fixed and username != self.fixed):
            raise PermissionError("invalid account transition")
        address, revision, cards = await discover(self.config, username, password)
        account, agent = identity(address, self.config["organization"])
        if account != username or self.fixed and self.config["managed_bindings"][username]["agent"] != agent:
            raise PermissionError("wrong default Agent")
        if not self.client or self.closed or not self.authorized(ws):
            raise PermissionError("owner offline")
        candidate = self.account(username, address, revision)
        candidate.cards = cards
        try:
            await candidate.configure(enqueue_message=None, storage_scope=address + "/" + revision)
            candidate.bind_client(self.client)
            candidate.sessions.reserve = lambda sid, project: self.ownership.permits(
                [sid, project], "secretary:" + digest(address, revision), claim=True)
            await candidate.start()
            await candidate.connection.login(str(ws._jiuwen_ws_id), password)
            while not self.ready(candidate):
                if (self.closed or not self.authorized(ws) or candidate.connection.state == "closed"
                        or candidate.service.transport.center.requires_login(address)):
                    raise PermissionError("activation cancelled")
                await asyncio.sleep(.15)
                await candidate.connection.sync()
            if self.closed or not self.authorized(ws) or self.current or candidate.client is not self.client:
                raise PermissionError("stale login")
            candidate.web.channel = self.channel
            self.agent, self.cards = address, cards
            self.owner_key = digest(address, revision)
            self.epoch = uuid4().hex
            self.current = candidate
            await candidate.web.notify(candidate.connection.active.principal)
        except BaseException:
            if self.current is candidate:
                await self.logout()
            else:
                await candidate.close()
            raise

    async def _retire(self, current):
        active = current.connection.active
        current.connection.active = None
        current.connection.state = "closed"
        current.service.active = None
        current.monitor.cancel()
        tasks = tuple(self.inflight)
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
            if active:
                await current.service.disconnect(active)
            return await current.service.transport.center.logout(current.service.address)
        except Exception:
            return False
        finally:
            await current.close()

    async def logout(self):
        if self.current:
            current, self.current = self.current, None
            self.epoch, self.owner_key = uuid4().hex, ""
            self.retiring = asyncio.create_task(self._retire(current))
        if not self.retiring:
            return True
        retiring = self.retiring
        try:
            return await asyncio.shield(retiring)
        finally:
            if retiring.done() and self.retiring is retiring:
                self.retiring = None

    async def recover(self, ws, req_id, params, session_id, user_id=None):
        if self.fixed and isinstance(params, dict) and params:
            if set(params) == {"password", "epoch"}:
                params = dict(params, username=self.fixed)
            elif params.get("action") != "logout":
                return await self.channel.send_response(ws, req_id, ok=False, error="invalid_or_busy")
        return await super().recover(ws, req_id, params, session_id, user_id)

    def restricted(self, env):
        if self.lock.locked() or self.retiring or self.closed or not hasattr(self, "ownership"):
            return True
        if not self.ownership.permits(identifiers(env), self.owner_key):
            return True
        if self.current and not self.ready(self.current):
            return True
        return super().restricted(env)

    def permits_push(self, wire):
        if self.closed or self.retiring or self.lock.locked() or not hasattr(self, "ownership"):
            return False
        ids = set(object_ids(wire))
        return not ids or self.ownership.permits(ids, self.owner_key)

    def filter_reply(self, env, reply, epoch, *, owner=None):
        # A successful creation belongs to the initiating account even when the
        # response arrives after logout. Never publish its ID to the next user.
        actor = self.owner_key if owner is None and epoch == self.epoch else owner
        if (actor and reply.ok and isinstance(reply.payload, dict)
                and env.method in ("session.create", "project.create")):
            self.ownership.permits([reply.payload.get("session_id"), reply.payload.get("project_id")],
                                   actor, claim=True)
        if epoch != self.epoch or self.lock.locked():
            raise PermissionError("account changed")
        if not reply.ok or not isinstance(reply.payload, dict):
            return reply
        data = dict(reply.payload)
        for name in ("sessions", "projects"):
            rows = data.get(name)
            if isinstance(rows, list):
                def visible(row):
                    return self.ownership.permits([row.get("id"), *object_ids(row)], self.owner_key)
                data[name] = [row for row in rows if isinstance(row, dict) and visible(row)]
                if "total" in data and len(rows) != len(data[name]):
                    data["total"] = len(data[name])
        return replace(reply, payload=data)

    async def stream(self, client, envelope):
        if not self.current or self.restricted(envelope):
            raise PermissionError("no active owner")
        self.ownership.permits(identifiers(envelope), self.owner_key, claim=True)
        task = asyncio.current_task()
        self.inflight.add(task)
        try:
            async with aclosing(super().stream(client, envelope)) as stream:
                async for chunk in stream:
                    yield chunk
        finally:
            self.inflight.discard(task)

    def route(self, name):
        async def invoke(ws, rid, params, session_id, user_id=None):
            current = self.current
            if (not self.authorized(ws) or not current or self.lock.locked() or not self.ready(current)
                    or not isinstance(params, dict) or params.get("epoch") != self.epoch):
                return await self.channel.send_response(ws, rid, ok=False, error="stale_session")
            handler = current.web.view if name == "view" else current.web.handler(name)
            await handler(ws, rid, {k: v for k, v in params.items() if k != "epoch"}, session_id, user_id)
        return invoke

    async def workspace(self, ws, rid, params, session_id, user_id=None):
        from ..workspace.policy_file import PolicyFileError
        from ..workspace.setup import handle
        current, epoch = self.current, self.epoch

        def active():
            return (self.workspace_setup and current and current is self.current and self.epoch == epoch
                    and not self.lock.locked() and self.authorized(ws) and self.status()["state"] == "online")

        if not isinstance(params, dict) or params.get("epoch") != epoch or not active():
            return await self.channel.send_response(ws, rid, ok=False, error="stale_session")
        try:
            if params.get("action") == "reset":
                if set(params) != {"action", "epoch", "version"} or self.inflight:
                    raise PolicyFileError("reset_busy" if self.inflight else "invalid_reset")
                current.service.reset_workspace(params["version"])
                self.epoch = uuid4().hex  # Invalidate pending previews and stale tabs.
                payload = self.status()
            else:
                payload = await handle(self.workspace_setup, current.service.expected, self.cards,
                                       current.service_config, epoch, {k: v for k, v in params.items() if k != "epoch"},
                                       active, current.service.activate_reception)
        except PolicyFileError as exc:
            return await self.channel.send_response(ws, rid, ok=False, error="invalid_policy_file",
                                                    payload={"reason": str(exc)})
        except Exception:
            # Do not expose local paths, parser traces or policy fragments on failure.
            return await self.channel.send_response(ws, rid, ok=False, error="workspace_unavailable")
        await self.channel.send_response(ws, rid, ok=True, payload=payload)

    def register_web(self, channel):
        self.channel = channel
        if not self.fixed:
            channel.register_method("opa.session.register", self.register, local_only=True)
        channel.register_method("opa.session.recover", self.recover, local_only=True)
        channel.register_method("opa.session.view", self.route("view"), local_only=True)
        if self.workspace_setup:
            channel.register_method("opa.session.workspace", self.workspace, local_only=True)
        for method in WEB_REQUESTS:
            channel.register_method("opa.owner." + method, self.route(method), local_only=True)
