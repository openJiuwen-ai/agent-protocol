"""Shared TLS/listener resources; no business routing here."""

import asyncio
import hashlib
import time
from functools import partial

from aiohttp import ClientRequest, ClientSession, ClientTimeout, DummyCookieJar, TCPConnector, web

from .contracts import PeerContext
from .errors import PeerAuthenticationError, RPCError
from .transport import OPATransport


def certificate_fingerprint(transport):
    tls = transport.get_extra_info("ssl_object") if transport else None
    cert = tls.getpeercert(binary_form=True) if tls else None
    if not cert:
        raise PeerAuthenticationError("Mutual TLS certificate required")
    return hashlib.sha256(cert).hexdigest()


class PinnedClientRequest(ClientRequest):
    """Check the actual connected peer before send() writes HTTP headers/body.

    Uses aiohttp's ClientSession.request_class extension point, preserving its
    SSLContext chain/hostname/client-certificate verification and pooling.
    """

    def __init__(self, *args, expected_peer, authenticate, **kwargs):
        self.expected_peer, self.authenticate = expected_peer, authenticate
        super().__init__(*args, **kwargs)

    async def send(self, conn):
        fingerprint = certificate_fingerprint(conn.transport)
        if fingerprint != self.expected_peer.tls_fingerprint:
            raise PeerAuthenticationError("Peer certificate pin mismatch")
        try:
            node = await self.authenticate(tls_fingerprint=fingerprint)
        except RPCError as exc:
            raise PeerAuthenticationError("Peer certificate is not active") from exc
        if node != self.expected_peer.node:
            raise PeerAuthenticationError("Certificate does not identify target node")
        return await super().send(conn)


async def no_redirects(request, handler):
    # Runs inside aiohttp's redirect loop, so rejection happens before another request.
    response = await handler(request)
    if 300 <= response.status < 400:
        response.close()
        from .errors import TransportError
        raise TransportError("Peer redirects are not supported")
    return response


class AiohttpOPATransport(OPATransport):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._runner = self._site = self._maintenance = None
        self._sessions, self._used, self._active_routes = {}, {}, {}

    @property
    def endpoint(self):
        if not self.config.listen_enabled:
            return None
        if self._runner is None or not self._runner.addresses:
            raise RuntimeError("Transport listener has not started")
        host = self.config.host
        if ":" in host:
            host = f"[{host}]"
        return f"{self.scheme}://{host}:{self._runner.addresses[0][1]}{self.config.peer_path}"

    async def _start_io(self):
        if self.config.listen_enabled:
            app = web.Application(client_max_size=self.config.max_message_bytes)
            self._register_routes(app)
            self._runner = web.AppRunner(app, handler_cancellation=True,
                                         shutdown_timeout=0.2, access_log=None)
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, self.config.host, self.config.port,
                                     ssl_context=self.config.server_tls)
            await self._site.start()
        self._maintenance = asyncio.create_task(self._maintain(), name="opa-peer-maintenance")

    async def _stop_io(self):
        if self._maintenance:
            self._maintenance.cancel()
            await asyncio.gather(self._maintenance, return_exceptions=True)
            self._maintenance = None
        if self._site:
            await self._site.stop()
            self._site = None
        await self._close_protocol()
        for session in list(self._sessions.values()):
            await session.close()
        self._sessions.clear()
        self._used.clear()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    def _session_for(self, route):
        session = self._sessions.get(route)
        if session is None or session.closed:
            session = ClientSession(
                connector=TCPConnector(ssl=self.config.client_tls, limit=self.config.max_inflight,
                                       keepalive_timeout=self.config.peer_idle_s),
                request_class=partial(PinnedClientRequest, expected_peer=route,
                                      authenticate=self.handler.authenticate_peer),
                timeout=ClientTimeout(total=self.config.rpc_timeout_s,
                                      connect=self.config.connect_timeout_s),
                cookie_jar=DummyCookieJar(), trust_env=False, middlewares=(no_redirects,),
            )
            self._sessions[route] = session
        self._used[route] = time.monotonic()
        return session

    async def _authenticate_request(self, request):
        try:
            async with asyncio.timeout(self.config.connect_timeout_s):
                fingerprint = certificate_fingerprint(request.transport)
                node = await self.handler.authenticate_peer(tls_fingerprint=fingerprint)
                if not isinstance(node, str) or not node:
                    raise PeerAuthenticationError("Invalid authenticated node")
            return PeerContext(node=node, via="http" if self.scheme == "https" else "websocket",
                               tls_fingerprint=fingerprint)
        except (RPCError, PeerAuthenticationError, TimeoutError):
            raise web.HTTPUnauthorized(text="Peer certificate not authorized") from None

    async def _maintain(self):
        while True:
            await asyncio.sleep(min(self.config.ping_interval_s, self.config.peer_idle_s, 1.0))
            for route, used in list(self._used.items()):
                if self._active_routes.get(route, 0):
                    continue
                if time.monotonic() - used > self.config.peer_idle_s:
                    await self._close_route(route)
                    session = self._sessions.pop(route, None)
                    if session:
                        await session.close()
                    self._used.pop(route, None)
                    self._verified.pop(route, None)
                else:
                    await self._keepalive(route)

    async def _close_protocol(self): pass
    async def _close_route(self, route): pass
    async def _keepalive(self, route): pass
