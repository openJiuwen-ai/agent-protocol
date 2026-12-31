"""WebSocket binding. RPC handlers run independently of the socket reader."""

import asyncio
import time
from collections import deque
from uuid import uuid4

from aiohttp import ClientError, ClientConnectorError, WSServerHandshakeError, WSMsgType, web

from ._aiohttp_io import AiohttpOPATransport
from .contracts import PeerContext
from .errors import PeerAuthenticationError, ProtocolError, TransportError, Undelivered, application_error
from .rpc import decode, encode, response_result
from .transport import mark_request_started


class _RPCSocket:
    def __init__(self, owner, socket, peer):
        self.owner, self.socket, self.peer = owner, socket, peer
        self.pending, self.handlers = {}, set()
        self.expired = deque(maxlen=1000)
        self.last_ping = time.monotonic()
        self.reader = asyncio.create_task(self._read(), name="opa-ws-reader")

    @property
    def closed(self):
        return self.socket.closed or self.reader.done()

    async def call(self, method, params, timeout_s):
        rpc_id = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[rpc_id] = future
        self.owner._record("send_request", rpc_id, method, self.peer.node)
        try:
            async with asyncio.timeout(timeout_s):
                mark_request_started(method)
                await self.socket.send_str(encode({"jsonrpc": "2.0", "id": rpc_id,
                                                  "method": method, "params": params}))
                raw = await future
                limit = (self.owner.config.max_file_response_bytes if method == "opa.file.get"
                         else self.owner.config.max_message_bytes)
                if len(raw.encode()) > limit:
                    raise ProtocolError("Response exceeds size limit")
                self.owner._record("receive_response", rpc_id, method, self.peer.node)
                return response_result(raw, rpc_id)
        finally:
            self.pending.pop(rpc_id, None)
            if not future.done():
                future.cancel()
            self.expired.append(rpc_id)

    async def _respond(self, raw):
        response = await self.owner._serve_rpc(self.peer, raw)
        if response is not None and not self.socket.closed:
            await self.socket.send_str(encode(response))

    async def _read(self):
        failure = TransportError("Peer WebSocket disconnected")
        try:
            async for frame in self.socket:
                if frame.type != WSMsgType.TEXT:
                    if frame.type in (WSMsgType.ERROR, WSMsgType.BINARY):
                        raise ProtocolError("Invalid WebSocket frame")
                    continue
                try:
                    envelope = decode(frame.data)
                except (ValueError, UnicodeError):
                    envelope = None
                if isinstance(envelope, dict) and "method" not in envelope and ("result" in envelope or "error" in envelope):
                    rpc_id = envelope.get("id")
                    if not isinstance(rpc_id, str):
                        raise ProtocolError("Invalid response id")
                    future = self.pending.get(rpc_id)
                    if future is None:
                        if rpc_id in self.expired:
                            continue
                        raise ProtocolError("Unknown response id")
                    if not future.done():
                        future.set_result(frame.data)
                else:
                    # Bound scheduled handlers too, before they enter the shared dispatcher.
                    if len(self.owner._ws_jobs) >= self.owner.config.max_inflight:
                        if isinstance(envelope, dict) and type(envelope.get("id")) in (str, int):
                            await self.socket.send_str(encode({"jsonrpc": "2.0", "id": envelope["id"],
                                "error": application_error("busy", retryable=True, retry_after=1).as_dict()}))
                        continue
                    if len(frame.data.encode()) > self.owner.config.max_message_bytes:
                        raise ProtocolError("Request exceeds size limit")
                    job = asyncio.create_task(self._respond(frame.data), name="opa-ws-handler")
                    self.handlers.add(job)
                    self.owner._ws_jobs.add(job)
                    def done(t):
                        self.handlers.discard(t)
                        self.owner._ws_jobs.discard(t)
                        if not t.cancelled():
                            t.exception()  # Consume send failures after disconnect.
                    job.add_done_callback(done)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = exc
        finally:
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(failure)
            jobs = list(self.handlers)
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            await self.socket.close()

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        await self.socket.close()


class WebSocketOPATransport(AiohttpOPATransport):
    scheme = "wss"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._connections, self._dial_locks = {}, {}
        self._accepted, self._ws_jobs = set(), set()

    def _register_routes(self, app):
        app.router.add_get(self.config.peer_path, self._handle_socket)

    async def _handle_socket(self, request):
        peer = await self._authenticate_request(request)
        socket = web.WebSocketResponse(max_msg_size=max(self.config.max_file_response_bytes,
                                                        self.config.max_message_bytes), compress=False)
        await socket.prepare(request)
        connection = _RPCSocket(self, socket, peer)
        self._accepted.add(connection)
        try:
            await connection.reader
        finally:
            self._accepted.discard(connection)
            await connection.close()
        return socket

    async def _connection(self, route):
        lock = self._dial_locks.setdefault(route, asyncio.Lock())
        async with lock:
            connection = self._connections.get(route)
            if connection is None or connection.closed:
                if connection:
                    await connection.close()
                socket = await self._session_for(route).ws_connect(
                    route.endpoint, max_msg_size=max(self.config.max_file_response_bytes,
                                                     self.config.max_message_bytes), compress=0)
                connection = _RPCSocket(self, socket, PeerContext(route.node, "websocket",
                                                   tls_fingerprint=route.tls_fingerprint))
                try:
                    info = await connection.call("opa.ping", {}, self.config.rpc_timeout_s)
                    self._check_peer_info(route, info)
                except BaseException:
                    await connection.close()
                    raise
                self._connections[route] = connection
            return connection

    async def _ensure_peer(self, route):
        # The connection itself verifies the version before it becomes reusable.
        return

    async def _request_peer(self, *, route, method, params, timeout_s):
        self._active_routes[route] = self._active_routes.get(route, 0) + 1
        self._used[route] = time.monotonic()
        try:
            # Apply revocation policy even if an authenticated connection is reused.
            node = await self.handler.authenticate_peer(tls_fingerprint=route.tls_fingerprint)
            if node != route.node:
                raise PeerAuthenticationError("Target certificate not active")
            connection = await self._connection(route)
            return await connection.call(method, params, timeout_s)
        except ClientConnectorError as exc:
            raise Undelivered("unreachable", retryable=True) from exc
        except WSServerHandshakeError as exc:
            raise Undelivered("bad_sender" if exc.status == 401 else "unreachable") from exc
        except ClientError as exc:
            raise TransportError("Peer WebSocket failed") from exc
        finally:
            self._active_routes[route] -= 1
            self._used[route] = time.monotonic()

    async def _close_route(self, route):
        connection = self._connections.pop(route, None)
        if connection:
            await connection.close()

    async def _keepalive(self, route):
        connection = self._connections.get(route)
        if connection and not connection.closed and time.monotonic() - connection.last_ping >= self.config.ping_interval_s:
            try:
                info = await connection.call("opa.ping", {}, self.config.rpc_timeout_s)
                self._check_peer_info(route, info)
                connection.last_ping = time.monotonic()
            except Exception:
                await self._close_route(route)

    async def _close_protocol(self):
        connections = set(self._connections.values()) | self._accepted
        await asyncio.gather(*(c.close() for c in connections), return_exceptions=True)
        self._connections.clear()
        self._accepted.clear()
        self._dial_locks.clear()
