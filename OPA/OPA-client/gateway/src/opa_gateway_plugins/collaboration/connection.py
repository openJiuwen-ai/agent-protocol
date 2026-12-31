"""Track an authenticated Work login and its current E2A generation."""
import asyncio
import time
from uuid import uuid4

from . import contracts as api
from .bindings import digest


class Connection:
    def __init__(self, service, client, agent, username, org):
        self.service, self.client = service, client
        self.agent, self.username, self.org = agent, username, org
        self.lock = asyncio.Lock()
        self.state = "closed"
        self.generation = 0
        self.version = 0
        self.session = self.source = self.active = self.login_context = None

    def verify(self, active):
        native = self.client.opa_connection if self.client else None
        if (not active or active != self.active or not native or native[0] != self.client.target
                or (hasattr(self.service, "lease_ready") and not self.service.lease_ready(active))
                or not self.source or native[1] != self.source.connection_id
                or self.state != "active" or self.session.session_expires_at.timestamp() <= time.time()):
            raise PermissionError("inactive connection")

    async def login(self, web_id, password):
        async with self.lock:
            if self.state != "closed":
                raise PermissionError("login already pending or active")
            ctx = api.LoginContext(web_connection_id=web_id, login_attempt_id=uuid4().hex)
            request = api.LoginRequest(username=self.username, password=password, agents=(self.agent,))
            session = await self.service.dispatch(request, ctx)
            if session.agents != (self.agent,) or not session.binding_ref:
                raise PermissionError("wrong login target")
            self.session, self.login_context = session, ctx
            self.version = 0
            self.state, self.source, self.active = "pending", None, None
            await self._sync()
            return self.state

    async def _event(self, event, source):
        result = await self.service.dispatch(api.ConnectionEvent(event=event), api.ConnectionContext(
            binding_ref=self.session.binding_ref, source=source))
        if result.status == "stale" or result.state_version < self.version:
            return
        active = None
        if result.state == "active":
            for member in result.active:
                p = member.principal
                if (member.binding_ref == self.session.binding_ref and member.source == self.source
                        and (p.agent, p.username, p.org) == (self.agent, self.username, self.org) and p.user_revision):
                    active = member
            if not active:
                self.active = None
                raise PermissionError("unverified principal")
        self.version, self.state, self.active = result.state_version, result.state, active

    async def _sync(self):
        if self.state == "closed":
            return
        if self.session.session_expires_at.timestamp() <= time.time():
            self.state, self.active = "closed", None
            return
        if self.client is None:
            return
        await self.client.refresh_opa_readiness()
        native = self.client.opa_connection
        if native and native[0] != self.client.target:
            self.active = None
            raise PermissionError("wrong target")
        if not native and self.source:
            self.active = None
            await self._event("disconnected", self.source)
            self.source = None
        elif native and (self.source is None or self.source.connection_id != native[1]):
            self.active = None
            previous = self.source
            self.generation += 1
            self.source = api.E2ASource(agent=self.agent, connection_id=native[1], generation=self.generation,
                                        target_ref=digest(str(native[0].endpoint), self.agent))
            try:
                await self._event("replaced" if previous else "ready", self.source)
            except BaseException:
                self.source = previous
                raise
        if self.state in ("pending", "suspended") or (self.state == "active" and not self.active):
            await self._event("get_state", self.login_context)

    async def sync(self):
        async with self.lock:
            await self._sync()

    async def cancel(self):
        async with self.lock:
            if self.state != "pending":
                raise PermissionError("not pending")
            await self._event("cancel_pending", self.login_context)
