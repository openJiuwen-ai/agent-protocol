"""Fixed-target AgentServer client adapter for the Gateway SDK."""
import asyncio
import logging
from contextlib import aclosing
from dataclasses import replace
from uuid import uuid4

from agent_gateway.common.security.link_tls import ClientTLS
from agent_gateway.southbound.contracts import ConnectionTarget, TransportKind
from agent_gateway.southbound.control.local import FixedTargetControl
from agent_gateway.southbound.data.push_hub import sourced_push_handler
from agent_gateway.southbound.data.transport import AgentDataTransport
from agent_gateway.southbound.data.websocket import WebSocketConnection
from opa_gateway_plugins.native_gateway.host_client import OwnerClientBase, StaticAgentClient, StaticRouter

from e2a.agent_models import AgentResponse
from opa_gateway_plugins.native_gateway.secretary_view import SecretaryView
from opa_gateway_plugins.native_gateway.web_secretary import targets_secretary
from opa_tool_common.collaboration.bindings import split_deployment


class OPAConnection(WebSocketConnection):
    """Invalidate the binding on every connect, including automatic reconnects."""
    generation = None

    async def connect(self, uri, extra_headers=None):
        self.generation = None
        await super().connect(uri, extra_headers=extra_headers)
        self.generation = uuid4().hex

    async def disconnect(self):
        self.generation = None
        await super().disconnect()


class FixedTransport(AgentDataTransport):
    def __init__(self, target):
        self.target = target
        tls = ClientTLS.from_env("agent_server")
        self.socket = OPAConnection(ping_interval=20, ping_timeout=600, ssl_context=tls.ssl_context(target.endpoint))
        super().__init__(websocket_factory=lambda: self.socket)

    @property
    def server_ready(self):
        return self.socket.server_ready

    @property
    def agent_ready(self):
        return self.socket.agent_ready

    @property
    def can_reconnect(self):
        return self.socket.can_reconnect

    def set_push_handler(self, handler):
        self.socket.set_server_push_handler(sourced_push_handler(self.target, handler) if handler else None)


class SourcedClient(StaticAgentClient):
    def __init__(self, uri):
        self.target = ConnectionTarget(TransportKind.WEBSOCKET, uri)
        self.transport = FixedTransport(self.target)
        control = FixedTargetControl(self.target)
        super().__init__(control, StaticRouter(control), self.transport,
                         shared_directory_layout=not split_deployment())

    @staticmethod
    def dedicated_client(uri):
        return SourcedClient(uri)

    _checked_generation = None
    _check_health = False

    async def refresh_opa_readiness(self):
        # A cold Front can send its only connection.ack before the Worker is ready.
        # Check the same transport, never infer readiness from a login or elapsed time.
        from opa_gateway_plugins.collaboration.bridge import envelope
        self._check_health = True
        socket = self.transport.socket
        generation = socket.generation
        if not generation or not socket.socket_connected:
            self._checked_generation = None
            return
        try:
            request = envelope("health_check.get_conf", None)
            response = await self.send_request(request, timeout=3)
            ready = (response.ok and response.request_id == request.request_id
                     and response.payload.get("agent_ready") is True)
            self._checked_generation = generation if ready and socket.generation == generation else None
        except Exception:
            self._checked_generation = None
            raise

    @property
    def opa_connection(self):
        socket = self.transport.socket
        if socket.generation and socket.socket_connected and (
                self._checked_generation == socket.generation if self._check_health else socket.agent_ready):
            return self.target, socket.generation
        return None

    async def send_sourced_stream(self, envelope):
        binding = self.opa_connection
        if not binding:
            raise ConnectionError("OPA AgentServer unavailable")
        async with aclosing(self.transport.send_request_stream(self.target, envelope)) as stream:
            async for item in stream:
                if binding != self.opa_connection or item.source.target != self.target:
                    raise PermissionError("stale AgentServer connection")
                yield item


class OwnerClient(OwnerClientBase):
    """Keep normal requests on the SDK client. Only bridge authenticated owner streams."""
    agent_client_mode = "websocket"
    requires_initial_connection = True

    def __init__(self, app):
        self.app = app
        self.shared_directory_layout = not split_deployment()
        self.raw = None
        self.push = None

    async def connect(self, uri):
        if self.raw is None:
            self.raw = SourcedClient(uri)
            self.raw.set_server_push_handler(self.push)
        await self.raw.connect(uri)
        runtime = self.app.runtime
        if hasattr(runtime, "attach_transport"):
            runtime.attach_transport(self.raw)

    async def disconnect(self):
        if self.raw:
            await self.raw.disconnect()

    @property
    def server_ready(self):
        return bool(self.raw and self.raw.server_ready)

    @property
    def agent_ready(self):
        if self.raw and getattr(self.raw, "_check_health", False):
            return self.raw.opa_connection is not None
        return bool(self.raw and self.raw.agent_ready)

    @property
    def can_reconnect(self):
        return bool(self.raw and self.raw.can_reconnect)

    def set_server_push_handler(self, handler):
        async def receive(wire):
            check = getattr(self.app.runtime, "permits_push", None)
            if check is None or check(wire):
                await handler(wire)

        self.push = receive if handler else None
        if self.raw:
            self.raw.set_server_push_handler(self.push)

    def set_or_update_server_config(self, *, config, env=None):
        if self.raw:
            self.raw.set_or_update_server_config(config=config, env=env)

    async def send_request(self, envelope, *, timeout=None):
        params = envelope.params or {}
        runtime = self.app.runtime
        if hasattr(runtime, "restricted") and runtime.restricted(envelope):
            return AgentResponse(envelope.request_id, envelope.channel, ok=False,
                                 payload={"code": "FORBIDDEN", "error": "OPA secretary session"})
        tui = (envelope.channel == "tui" and envelope.user_id in (None, "", "tui")
               and self.app.is_enabled() and runtime.tui and runtime.view is not None)
        if envelope.channel in ("web", "tui") and targets_secretary(params, envelope.session_id):
            if tui and envelope.method == "session.preview":
                sid = params.get("session_id") or envelope.session_id
                count = params.get("count", 30)
                count = max(1, min(count, 100)) if type(count) is int else 30
                view = SecretaryView(runtime.state, runtime.messaging)
                preview = await asyncio.to_thread(view.preview, "tui", str(sid), count)
                return AgentResponse(envelope.request_id, "tui", ok=preview is not None,
                                     payload=preview or {"code": "NOT_FOUND", "error": "Session not found"})
            return AgentResponse(envelope.request_id, envelope.channel, ok=False,
                                 payload={"code": "FORBIDDEN", "error": "OPA secretary sessions are read-only"})
        session = params.get("session_id") or envelope.session_id
        lifecycle = (runtime if getattr(runtime, "work", True) and callable(getattr(runtime, "session_ended", None))
                     else getattr(runtime, "bridge", None))
        ending = (envelope.method == "session.delete" and lifecycle
                  and isinstance(session, str) and session and envelope.session_id in (None, "", session)
                  and self._authenticated_owner(envelope))
        end_context = None
        if ending and callable(getattr(lifecycle, "session_end_context", None)):
            try:
                end_context = lifecycle.session_end_context(envelope, session)
            except PermissionError:
                ending = False
        epoch = getattr(runtime, "epoch", None)
        owner = getattr(runtime, "owner_key", None)
        reply = await self.raw.send_request(envelope, timeout=timeout)
        if ending and reply.ok:
            # The host deletion has committed. Do not report a failed deletion if a peer is offline.
            try:
                result = await lifecycle.session_ended(envelope, session,
                    **({"principal": end_context} if end_context is not None else {}))
                if not result["closed"]:
                    logging.getLogger(__name__).warning("OPA session close not confirmed by all peers")
            except Exception:
                logging.getLogger(__name__).exception("OPA session close notification failed")
        if hasattr(runtime, "filter_reply"):
            reply = runtime.filter_reply(envelope, reply, epoch, owner=owner)
        if tui and envelope.method == "session.list" and not params.get("offset") and reply.ok:
            view = SecretaryView(runtime.state, runtime.messaging)
            extra = await asyncio.to_thread(view.sessions, "tui")
            if extra:
                data = dict(reply.payload or {})
                rows = data.get("sessions") or []
                data["total"] = (data.get("total") or len(rows)) + len(extra)
                data["sessions"] = [*rows, *(dict(row, project_dir=params.get("project_dir", "")) for row in extra)]
                return replace(reply, payload=data)
        return reply

    def owner(self, env):
        return bool(env.method == "chat.send" and env.session_id and self._authenticated_owner(env))

    def _authenticated_owner(self, env):
        if not self.app.is_enabled():
            return False
        if env.channel == "tui":
            return self.app.runtime.tui and env.user_id in (None, "", "tui")
        if env.channel != "web" or not env.user_id:
            return False
        ws_id = (env.channel_context or {}).get("ws_id")
        peer = self.app.channel.ws_by_id(ws_id) if ws_id else None
        return (peer is not None and not getattr(peer, "closed", False)
                and getattr(peer, "verified_user_id", None) == env.user_id
                and env.user_id in self.app.runtime.mapping)

    async def send_request_stream(self, envelope):
        runtime = self.app.runtime
        if hasattr(runtime, "restricted") and runtime.restricted(envelope):
            raise PermissionError("reserved secretary session")
        if envelope.channel in ("web", "tui") and targets_secretary(envelope.params or {}, envelope.session_id):
            raise PermissionError("OPA secretary sessions are read-only")
        stream = (self.app.runtime.stream(self.raw, envelope) if self.owner(envelope)
                  else self.raw.send_request_stream(envelope))
        async with aclosing(stream) as chunks:
            async for chunk in chunks:
                yield chunk
