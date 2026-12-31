"""Nginx/Nchan binding for the existing OPA peer RPC protocol."""

import asyncio
from dataclasses import dataclass
import logging
import re
from urllib.parse import urlsplit
from uuid import uuid4

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector, WSMsgType
from opa_service.communication import OPATransport
from opa_service.communication._aiohttp_io import no_redirects
from opa_service.communication.contracts import PeerContext
from opa_service.communication.errors import ProtocolError, Undelivered, application_error
from opa_service.communication.rpc import decode, encode, response_result
from opa_service.communication.transport import mark_request_started

from .core.ports import ConversationClosed

BINDING = "https://opa.example/bindings/http-ws-relay/v1"
MAX_MESSAGE = 1024 * 1024
ROUTE = re.compile(r"r-[0-9a-f]{32}")
RPC_ID = re.compile(r"[0-9a-f]{32}")
log = logging.getLogger(__name__)


def route_prefix(tenant):
    route, _, suffix = tenant.partition("/") if isinstance(tenant, str) else ("", "", "")
    if not ROUTE.fullmatch(route) or not suffix:
        raise ValueError("Relay requires a complete tenant address")
    return route


def binding_address(card, url):
    for interface in ((card or {}).get("data", {}).get("supportedInterfaces") or ()):
        if (interface.get("url") == url and interface.get("protocolBinding") == BINDING
                and interface.get("protocolVersion") == "1.0"):
            tenant = interface.get("tenant")
            try:
                route_prefix(tenant)
            except ValueError:
                continue
            return tenant
    return None


@dataclass(frozen=True)
class RelayRoute:
    node: str
    account: str
    sender: str


class RelayTransport(OPATransport):
    scheme = "wss"

    def __init__(self, *, config, handler, url):
        super().__init__(config=config, handler=handler)
        target = urlsplit(url)
        if (target.scheme != "wss" or not target.hostname or not target.path
                or target.path.endswith("/") or target.username is not None
                or target.query or target.fragment):
            raise ValueError("relay_url must be a complete wss:// endpoint")
        self.url = url
        self.publisher = target._replace(scheme="https").geturl()
        self.connection_route = None
        self.on_connect = None
        self.collaboration_handler = None
        self._pending = {}
        self._frames = set()
        self._session = self._receiver = None
        self._ready = asyncio.Event()

    @property
    def endpoint(self):
        return self.url

    def tenant(self, account):
        if self.connection_route is None:
            raise Undelivered("relay_disconnected", retryable=True)
        return f"{self.connection_route}/{account}/{self.config.node}"

    async def wait_ready(self):
        async with asyncio.timeout(10):
            await self._ready.wait()

    def _validate_remote_route(self, route):
        if not isinstance(route, RelayRoute):
            raise Undelivered("unreachable")

    async def _ensure_peer(self, route):
        # Each RPC response is authenticated against the current Agent Card.
        pass

    async def _authenticate_rpc(self, peer):
        # The signed envelope was validated before entering the shared RPC handler.
        return peer.node

    async def _start_io(self):
        self._session = ClientSession(
            connector=TCPConnector(ssl=self.config.client_tls),
            timeout=ClientTimeout(total=10), trust_env=False, middlewares=(no_redirects,),
        )
        self._receiver = asyncio.create_task(self._receive(), name="opa-relay")

    async def _stop_io(self):
        if self._receiver:
            self._receiver.cancel()
            await asyncio.gather(self._receiver, return_exceptions=True)
            self._receiver = None
        for task in self._frames:
            task.cancel()
        await asyncio.gather(*self._frames, return_exceptions=True)
        if self._session:
            await self._session.close()
            self._session = None

    async def _receive(self):
        delay = 1
        while True:
            publication = None
            try:
                async with asyncio.timeout(10):
                    ws = await self._session.ws_connect(
                        self.url, max_msg_size=MAX_MESSAGE, heartbeat=25, autoclose=True,
                    )
                async with ws:
                    delay = 1
                    routes = ws._response.headers.getall("OPA-Route", [])
                    if len(routes) != 1 or not ROUTE.fullmatch(routes[0]):
                        raise ProtocolError("Relay did not return one valid OPA-Route")
                    self.connection_route = routes[0]
                    self._ready.set()
                    if self.on_connect is not None:
                        publication = asyncio.create_task(self.on_connect())
                    async for frame in ws:
                        if frame.type == WSMsgType.TEXT and len(self._frames) < self.config.max_inflight * 2:
                            task = asyncio.create_task(self._handle_frame(frame.data))
                            self._frames.add(task)
                            task.add_done_callback(self._frames.discard)
            except (ClientError, TimeoutError, OSError, ProtocolError) as exc:
                log.warning("OPA Relay connection interrupted (%s)", type(exc).__name__)
            finally:
                self.connection_route = None
                self._ready.clear()
                for future, *_ in self._pending.values():
                    if not future.done():
                        future.set_exception(Undelivered("relay_disconnected", outcome_unknown=True, retryable=True))
                if publication is not None:
                    publication.cancel()
                    await asyncio.gather(publication, return_exceptions=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _publish(self, destination, signed, *, method=None):
        envelope = {"opa-route": destination, "message": signed}
        if method is not None:
            envelope["replyTo"] = signed["source"]
        body = encode(envelope).encode()
        if len(body) > MAX_MESSAGE:
            raise Undelivered("message_too_large")
        if method is not None:
            mark_request_started(method)
        async with self._session.post(
            f"{self.publisher}/{route_prefix(destination)}", data=body,
            headers={"Content-Type": "application/json"}, allow_redirects=False,
        ) as response:
            if response.status == 202:
                raise Undelivered("unreachable", retryable=True)
            if response.status != 201:
                raise Undelivered("relay_publish_failed", outcome_unknown=response.status >= 500,
                                  retryable=response.status >= 500)

    async def _request_peer(self, *, route, method, params, timeout_s):
        await self._ready.wait()
        recipient = await self.handler.directory.find_account(route.account)
        destination = binding_address(recipient, self.url)
        if destination is None:
            raise Undelivered("unreachable", retryable=True)
        rpc_id = uuid4().hex
        request = {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params}
        source = self.tenant(route.sender)
        signed = await self.handler.sign_relay(route.sender, route.account, source, destination, request)
        log.debug("OPA Relay sending rpc=%s method=%s created_at=%s valid_until=%s",
                  rpc_id, method, signed["created_at"], signed["valid_until"])
        future = asyncio.get_running_loop().create_future()
        self._pending[rpc_id] = future, route, source, destination
        try:
            await self._publish(destination, signed, method=method)
            return response_result(encode(await future), rpc_id)
        except (ClientError, OSError) as exc:
            raise Undelivered("unreachable", outcome_unknown=True, retryable=True) from exc
        finally:
            self._pending.pop(rpc_id, None)
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()

    async def _handle_frame(self, raw):
        rpc_id = None
        try:
            body = decode(raw)
            signed = body["message"]
            sender, recipient = signed["from"]["owner"], signed["to"]
            source, destination, rpc = signed["source"], signed["destination"], signed["rpc"]
            if (recipient not in self.handler.local_accounts or
                    body["opa-route"] != destination or destination != self.tenant(recipient)):
                return
            rpc_id = rpc["id"]
            card = await self.handler._verify(signed)
            if signed["kind"] != "relay-rpc" or binding_address(card, self.url) != source:
                return
            if "method" not in rpc:
                pending = self._pending.get(rpc_id)
                if pending is not None:
                    future, route, expected_to, expected_from = pending
                    if (not future.done() and route.account == sender and route.sender == recipient
                            and (expected_to, expected_from) == (destination, source)):
                        future.set_result(rpc)
                return
            if body.get("replyTo") != source:
                return
            params = rpc.get("params", {})
            if self.collaboration_handler is not None:
                # Only enter the adapter after authenticating the envelope and full ARD tenant.
                if rpc["method"] not in ("opa.send", "opa.event", "opa.task.sync"):
                    return
                try:
                    result = await self.collaboration_handler(sender, recipient, source, rpc["method"], params)
                    response = dict(jsonrpc="2.0", id=rpc_id, result=result)
                except ConversationClosed:
                    response = dict(jsonrpc="2.0", id=rpc_id, error=application_error("conversation_closed").as_dict())
                except Exception:
                    response = dict(jsonrpc="2.0", id=rpc_id,
                                    error=dict(code=-32010, message="Collaboration request rejected"))
                reply = await self.handler.sign_relay(recipient, sender, destination, source, response)
                await self._publish(source, reply)
                return
            if rpc["method"] == "opa.deliver":
                message = params["message"]
                if message["from"] != signed["from"] or message["to"] != recipient:
                    return
            if rpc["method"] == "opa.task.sync":
                if params["task"]["requester_agent"] != card["identifier"]:
                    return
            response = await self._serve_rpc(PeerContext(self.handler.relay_node(sender), "relay"), encode(rpc))
            if response is not None:
                reply = await self.handler.sign_relay(recipient, sender, destination, source, response)
                await self._publish(source, reply)
        except Undelivered as exc:
            trace_id = rpc_id if isinstance(rpc_id, str) and RPC_ID.fullmatch(rpc_id) else None
            log.debug("OPA Relay frame rejected rpc=%s reason=%s", trace_id, exc.reason)
        except (KeyError, TypeError, AttributeError, ValueError, RecursionError, ClientError):
            return
        except Exception:
            log.warning("OPA Relay frame processing failed", exc_info=True)
