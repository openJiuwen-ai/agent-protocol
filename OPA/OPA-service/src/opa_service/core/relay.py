"""Registry-bound OPA3 frames over Nginx HTTPS publish and WSS subscribe."""
import asyncio
from base64 import urlsafe_b64encode, urlsafe_b64decode
import json
import logging
import ssl
from uuid import uuid4

import aiohttp
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key
from jsonschema import ValidationError

from .frame import unique_fields
from .rpc import OpaRpc
from .center import checked_url
from .opa import FRAME_PREFIX, FRAME_VERSION
from .ports import ConversationClosed, NotDelivered
from .protocol import epoch, timestamp, uid, validate
from .registry import ROUTE, DirectoryUnavailable

log = logging.getLogger(__name__)


class RelayTransport(OpaRpc):
    def __init__(self, *, gateway_id, relay_url, tls, center, timeout=10, keepalive=20, backoff=1):
        if not gateway_id or not tls.check_hostname or tls.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("Gateway identity and verified TLS required")
        if min(timeout, keepalive, backoff) <= 0:
            raise ValueError("positive timers required")
        if gateway_id != center.gateway_id or relay_url != center.relay_url:
            raise ValueError("Relay and Center must use the same Gateway and endpoint")
        self.center = center
        self.gateway_id = gateway_id
        self.relay_url = checked_url(relay_url, "wss")
        self.publisher = "https:" + relay_url[4:]
        self.tls, self.timeout, self.keepalive, self.backoff = tls, timeout, keepalive, backoff
        self.on_ready = None
        self.session = self.runner = self.socket = None
        self.pending = {}
        self.seen = {}
        self.task_cards = None
        self.jobs = set()
        self.connected = asyncio.Event()

    @property
    def ready(self):
        return self.socket is not None and not self.socket.closed

    async def start(self, receive, page):
        if self.runner:
            return
        self.receive, self.page = receive, page

        async def refuse_redirect(*args):
            raise ConnectionError("Relay redirect refused")

        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(refuse_redirect)
        self.session = aiohttp.ClientSession(trust_env=False, trace_configs=[trace],
                                             cookie_jar=aiohttp.DummyCookieJar())
        self.runner = asyncio.create_task(self._connect())

    async def stop(self):
        if not self.runner:
            return
        self.runner.cancel()
        await asyncio.gather(self.runner, return_exceptions=True)
        jobs = list(self.jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await self.session.close()
        self.runner = self.session = None

    def _spawn(self, coro):
        job = asyncio.create_task(coro)
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def _connect(self):
        delay = self.backoff
        while True:
            try:
                async with asyncio.timeout(self.timeout):
                    socket = await self.session.ws_connect(
                        self.relay_url, ssl=self.tls, heartbeat=self.keepalive, max_msg_size=1 << 20)
                routes = socket._response.headers.getall("OPA-Route", [])
                if len(routes) != 1 or not ROUTE.fullmatch(routes[0]):
                    await socket.close()
                    raise ConnectionError("missing OPA-Route")
                self.center.route = routes[0]
                self.socket = socket
                self.connected.set()
                delay = self.backoff
                if self.on_ready:
                    self._spawn(self.on_ready())
                async for frame in socket:
                    if frame.type == aiohttp.WSMsgType.TEXT:
                        if len(self.jobs) < 256:
                            self._spawn(self._incoming(socket, frame.data))
            except (OSError, aiohttp.ClientError, TimeoutError):
                log.warning("Relay unavailable, reconnecting")
            finally:
                self.center.route = None
                self.connected.clear()
                old, self.socket = self.socket, None
                for _, future, _ in list(self.pending.values()):
                    if not future.done():
                        future.set_exception(ConnectionError("Relay disconnected"))
                if old:
                    await old.close()
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    def _party(self, agent):
        self.center.signing_identity(agent)
        session = self.center.sessions[agent]
        return dict(agent=session.agent, bindingVersion=session.version)

    async def _incoming(self, socket, data):
        try:
            frame = json.loads(data, object_pairs_hook=unique_fields)
            validate("OPA3Frame", frame)
            now = self.center.clock()
            issued = epoch(frame["issuedAt"])
            if not now - 60 <= issued <= now + 5:
                return
            local, = [a for a, b in self.center.sessions.items() if b.agent == frame["to"]["agent"]]
            if type(frame["to"]["bindingVersion"]) is not int or frame["to"] != self._party(local):
                return
            remote = frame["from"]
            cards = self._cards(frame["payload"], local, incoming=True)
            row = await self._parties(local, remote["agent"], cards, outbound=False)
            if type(remote["bindingVersion"]) is not int or remote["bindingVersion"] != row["bindingVersion"]:
                return
            route = self.center._route(row, remote["agent"])
            sender, source = route["agent_id"], route["gateway_id"]
            sig = frame["sig"]
            validate("RegistrySignature", sig)
            encoded, = [k["publicKey"] for k in row["keys"] if k["kid"] == sig["kid"]]
            key = load_der_public_key(urlsafe_b64decode(encoded + "="))
            if not isinstance(key, Ed25519PublicKey):
                return
            value = sig.pop("value")
            key.verify(urlsafe_b64decode(value + "=="), FRAME_PREFIX + rfc8785.dumps(frame))
            now = self.center.clock()
            if not now - 60 <= issued <= now + 5:
                return
            replay = sender, frame["frameId"]
            self.seen = {k: expiry for k, expiry in self.seen.items() if expiry >= now}
            if replay in self.seen:
                return
            self.seen[replay] = issued + 60
            rpc = self.center.codec.payload(frame["payload"], (sender, local))
            if (socket is not self.socket or frame["to"] != self._party(local)
                    or not isinstance(rpc, dict) or rpc["jsonrpc"] != "2.0"):
                return
            if "method" in rpc:
                params = rpc["params"]
                active = {k["kid"] for k in row["keys"]}
                for signed in (params.get("message"), params.get("auth")):
                    if signed and signed["sig"]["kid"] not in active:
                        return
                if rpc["method"] in ("opa.send", "opa.event"):
                    msg = params["message"]
                    if msg["from"]["agent"] != sender or msg["to"] != local:
                        return
                if rpc["method"] == "opa.task.sync" and params["auth"]["agent"] != sender:
                    return
                await self._serve(socket, source, rpc, local, sender, cards)
                return
            entry = self.pending.get(rpc.get("id"))
            if not entry or entry[0] != (source, sender, local) or entry[1].done():
                return
            future = entry[1]
            if set(rpc) == {"jsonrpc", "id", "result"} and isinstance(rpc["result"], dict):
                result = rpc["result"]
                if "sig" in result and result["sig"]["kid"] not in {k["kid"] for k in row["keys"]}:
                    return
                future.set_result(result)
            elif set(rpc) == {"jsonrpc", "id", "error"} and isinstance(rpc["error"], dict):
                if rpc["error"].get("code") == -32004 and rpc["error"].get("message") == "not_delivered":
                    future.set_exception(NotDelivered("destination unavailable"))
                elif rpc["error"].get("data") == dict(reason="conversation_closed", retryable=False):
                    future.set_exception(ConversationClosed("conversation_closed"))
                else:
                    future.set_exception(ConnectionError("peer outcome unknown"))
        except (ValueError, TypeError, KeyError, RecursionError, ValidationError, InvalidSignature,
                PermissionError, DirectoryUnavailable, ConnectionError, TimeoutError):
            log.warning("Discarded invalid Relay frame")

    async def _write(self, socket, target, payload, sender, recipient, cards):
        account, name = self.center.identity(recipient)
        row = await self._parties(sender, name, cards, outbound=True)
        if row["username"] != account:
            raise PermissionError("recipient changed")
        if row["route"] != target or not socket or socket is not self.socket or socket.closed:
            raise NotDelivered("Relay route changed")
        kid, key = self.center.signing_identity(sender)
        frame = {"v": FRAME_VERSION, "frameId": str(uuid4()), "issuedAt": timestamp(self.center.clock()),
                 "from": self._party(sender), "to": dict(agent=name, bindingVersion=row["bindingVersion"]),
                 "payload": payload, "sig": dict(alg="EdDSA", kid=kid)}
        signature = key.sign(FRAME_PREFIX + rfc8785.dumps(frame))
        frame["sig"]["value"] = urlsafe_b64encode(signature).decode().rstrip("=")
        validate("OPA3Frame", frame)
        body = rfc8785.dumps(frame)
        if len(body) > 1 << 20:
            raise ValueError("Relay frame exceeds 1 MiB")
        try:
            async with asyncio.timeout(self.timeout):
                async with self.session.post(f"{self.publisher}/{target}", data=body, ssl=self.tls,
                                             headers={"Content-Type": "application/json"},
                                             allow_redirects=False) as response:
                    status = response.status
        except (aiohttp.ClientError, OSError, RuntimeError) as exc:
            raise ConnectionError("Relay write uncertain") from exc
        if status == 202:
            raise NotDelivered("no subscriber")
        if status != 201:
            raise ConnectionError("Relay publish failed")

    async def _call(self, card, method, params, sender, recipient):
        if card["relay_url"] != self.relay_url:
            raise NotDelivered("unconfigured Relay")
        target = card["gateway_id"]
        payload = self.center.codec.payload(dict(jsonrpc="2.0", method=method, params=params))
        cards = self._cards(payload, sender, incoming=False)
        if method == "opa.event":
            await self._write(self.socket, target, payload, sender, recipient, cards)
            return
        rpc_id = payload["id"] = uid("rpc")
        future = asyncio.get_running_loop().create_future()
        self.pending[rpc_id] = ((target, recipient, sender), future, cards)
        try:
            await self._write(self.socket, target, payload, sender, recipient, cards)
            async with asyncio.timeout(self.timeout):
                return await future
        finally:
            self.pending.pop(rpc_id, None)
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()
