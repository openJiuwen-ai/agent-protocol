"""HTTP POST JSON-RPC binding, with actual mTLS and certificate pinning."""

import asyncio
import time
from uuid import uuid4
from aiohttp import ClientError, ClientConnectorError, ClientTimeout, web

from ._aiohttp_io import AiohttpOPATransport
from .errors import PeerAuthenticationError, ProtocolError, TransportError, Undelivered
from .rpc import encode, response_result


class HttpOPATransport(AiohttpOPATransport):
    scheme = "https"

    def _register_routes(self, app):
        app.router.add_post(self.config.peer_path, self._handle_http)

    async def _handle_http(self, request):
        peer = await self._authenticate_request(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Expected application/json")
        try:
            async with asyncio.timeout(self.config.rpc_timeout_s):
                raw = await request.read()
        except TimeoutError:
            raise web.HTTPRequestTimeout() from None
        response = await self._serve_rpc(peer, raw)
        if response is None:
            return web.Response(status=204)
        return web.Response(text=encode(response), content_type="application/json")

    async def _request_peer(self, *, route, method, params, timeout_s):
        rpc_id = uuid4().hex
        raw = encode({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params})
        self._active_routes[route] = self._active_routes.get(route, 0) + 1
        try:
            session = self._session_for(route)
            self._record("send_request", rpc_id, method, route.node)
            async with session.post(route.endpoint, data=raw.encode(), allow_redirects=False,
                                    headers={"Content-Type": "application/json"},
                                    timeout=ClientTimeout(total=timeout_s,
                                        connect=min(timeout_s, self.config.connect_timeout_s))) as response:
                if response.status == 401:
                    raise PeerAuthenticationError("Peer rejected certificate identity")
                if response.status != 200:
                    raise TransportError(f"Peer HTTP status {response.status}")
                if response.content_type != "application/json":
                    raise ProtocolError("Peer did not return JSON")
                chunks, size = [], 0
                limit = self.config.max_file_response_bytes if method == "opa.file.get" else self.config.max_message_bytes
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > limit:
                        raise ProtocolError("Response exceeds size limit")
                    chunks.append(chunk)
                self._record("receive_response", rpc_id, method, route.node)
                return response_result(b"".join(chunks), rpc_id)
        except ClientConnectorError as exc:
            raise Undelivered("unreachable", outcome_unknown=False, retryable=True) from exc
        except ClientError as exc:
            raise TransportError("Peer HTTP connection failed") from exc
        finally:
            self._active_routes[route] -= 1
            self._used[route] = time.monotonic()
