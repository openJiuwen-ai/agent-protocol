"""Unified delivery semantics. Subclasses implement only network I/O."""

import asyncio
import time
from abc import ABC, abstractmethod
from collections import deque
from contextvars import ContextVar
from dataclasses import replace
from urllib.parse import urlsplit
from uuid import uuid4

from .contracts import METHODS, VERSION, OPATransportConfig, PeerContext, Route, wait_window
from .errors import (NotHere, PeerAuthenticationError, ProtocolError, RPCError,
                     TransportError, Undelivered, application_error)
from .rpc import decode, encode
from .sync_poller import SyncPoller


_unsent_method = ContextVar("opa_unsent_method", default=None)

def mark_request_started(method):
    if _unsent_method.get() == method:
        _unsent_method.set(None)


def check_receipt(result):
    if (not isinstance(result, dict) or result.get("receipt") not in {"accepted", "duplicate"}
            or ("state" in result and not isinstance(result["state"], dict))
            or ("reply" in result and not isinstance(result["reply"], dict))):
        raise ProtocolError("Invalid Receipt")
    return result


def check_task(task):
    return (isinstance(task, dict) and all(isinstance(task.get(k), str) and task[k]
                                         for k in ("requester_agent", "id")))


class OPATransport(ABC):
    scheme: str

    def __init__(self, *, config: OPATransportConfig, handler):
        self.config, self.handler = config, handler
        self._running = False
        self._lifecycle = asyncio.Lock()
        self._outgoing, self._incoming = set(), set()
        self._slots = asyncio.Semaphore(config.max_inflight)
        self._verified, self._peer_locks = {}, {}
        self.events = deque(maxlen=1000)
        self.poller = SyncPoller(self)

    @property
    def stats(self):
        return {"pending": len(self._outgoing), "handlers": len(self._incoming),
                "pollers": self.poller.count}

    def _record(self, event, rpc_id=None, method=None, peer=None):
        self.events.append({"event": event, "rpc_id": rpc_id, "method": method, "peer": peer})

    async def start(self):
        async with self._lifecycle:
            if self._running:
                return
            try:
                await self._start_io()
            except BaseException:
                await self._stop_io()
                raise
            self._running = True

    async def stop(self):
        async with self._lifecycle:
            self._running = False
            await self.poller.stop()
            tasks = list(self._outgoing | self._incoming)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._stop_io()
            self._verified.clear()
            self._peer_locks.clear()

    async def deliver(self, *, message, route, wait_ms=15000):
        wait_window(wait_ms)
        if not isinstance(message, dict):
            raise ValueError("message must be an object")
        effective = wait_ms if message.get("kind") == "request" else 0
        result = await self._call(route, "opa.deliver", {"message": message, "wait_ms": effective},
                                  timeout_s=effective / 1000 + self.config.rpc_grace_s)
        try:
            return check_receipt(result)
        except ProtocolError as exc:
            raise Undelivered("invalid_response", outcome_unknown=True) from exc

    async def ping(self, *, route):
        return await self._call(route, "opa.ping", {})

    async def sync_task(self, *, route, task, after_seq):
        if not check_task(task) or type(after_seq) is not int or after_seq < 0:
            raise ValueError("task identity and nonnegative after_seq required")
        result = await self._call(route, "opa.task.sync", {"task": task, "after_seq": after_seq})
        if (not isinstance(result.get("messages"), list) or len(result["messages"]) > 100
                or type(result.get("more")) is not bool
                or any(not isinstance(m, dict) for m in result["messages"])):
            raise ProtocolError("Invalid task sync page")
        return result

    async def get_file(self, *, route, ref):
        if not isinstance(ref, str) or not ref:
            raise ValueError("file ref required")
        return await self._call(route, "opa.file.get", {"ref": ref})

    async def watch_task_sync(self, *, local_agent, task, route):
        if not self._running:
            raise Undelivered("transport_stopped")
        if not check_task(task):
            raise ValueError("task identity required")
        await self.poller.watch(local_agent, task, route)

    async def unwatch_task_sync(self, *, local_agent, task, peer_node):
        await self.poller.unwatch(local_agent, task, peer_node)

    @staticmethod
    def _check_peer_info(route, info):
        if info.get("node") != route.node or not isinstance(info.get("versions"), list):
            raise PeerAuthenticationError("Peer node mismatch")
        if VERSION not in info["versions"]:
            raise application_error("unsupported_version")

    async def _ensure_peer(self, route):
        # Version metadata is per route (including pin), never a business identity header.
        lock = self._peer_locks.setdefault(route, asyncio.Lock())
        async with lock:
            if time.monotonic() - self._verified.get(route, float("-inf")) < self.config.ping_interval_s:
                return
            info = await self._request_peer(route=route, method="opa.ping", params={},
                                            timeout_s=self.config.rpc_timeout_s)
            self._check_peer_info(route, info)
            self._verified[route] = time.monotonic()

    def _validate_remote_route(self, route):
        if not route.endpoint:
            raise Undelivered("unreachable")
        url = urlsplit(route.endpoint)
        if url.scheme != self.scheme or not url.netloc or url.username or url.password or url.fragment:
            raise Undelivered("unsupported_endpoint")
        if not route.tls_fingerprint:
            raise Undelivered("bad_sender")

    async def _authenticate_rpc(self, peer):
        return await self.handler.authenticate_peer(tls_fingerprint=peer.tls_fingerprint)

    async def _call(self, route, method, params, timeout_s=None):
        if not self._running:
            raise Undelivered("transport_stopped")
        if method not in METHODS:
            raise ValueError("Unsupported Peer method")
        timeout_s = timeout_s or self.config.rpc_timeout_s
        # Freeze the caller's mutable objects before any suspension, including local delivery.
        params = decode(encode(params))
        if len(encode(params).encode()) > self.config.max_message_bytes:
            raise ValueError("Request exceeds size limit")
        if route.node != self.config.node:
            self._validate_remote_route(route)

        async def run():
            token = _unsent_method.set(method if self.scheme == "wss" else None)
            try:
                async with asyncio.timeout(timeout_s):
                    if route.node == self.config.node:
                        self._record("local_delivery", method=method, peer=route.node)
                        # A separate Task enters the same receiver; no network lock is held.
                        peer = PeerContext(self.config.node, "local")
                        if len(self._incoming) >= self.config.max_inflight:
                            raise application_error("busy", retryable=True, retry_after=1)
                        local_task = asyncio.current_task()
                        self._incoming.add(local_task)
                        try:
                            mark_request_started(method)
                            result = await self._invoke(peer, method, params)
                            if not isinstance(result, dict):
                                raise ProtocolError("Service must return an object")
                            raw = encode(result)
                            limit = (self.config.max_file_response_bytes if method == "opa.file.get"
                                     else self.config.max_message_bytes)
                            if len(raw.encode()) > limit:
                                raise ProtocolError("Response exceeds size limit")
                            return decode(raw)
                        finally:
                            self._incoming.discard(local_task)
                    async with self._slots:
                        if method != "opa.ping":
                            await self._ensure_peer(route)
                        result = await self._request_peer(route=route, method=method, params=params,
                                                          timeout_s=timeout_s)
                        if method == "opa.ping":
                            self._check_peer_info(route, result)
                        return result
            except RPCError as exc:
                data = exc.data if isinstance(exc.data, dict) else {}
                reason = data.get("reason", "internal_error" if exc.code == -32603 else exc.message)
                if reason == "not_here":
                    raise NotHere() from exc
                raise Undelivered(reason, outcome_unknown=data.get(
                                      "outcome_unknown", reason in {"internal_error", "unreachable"}
                                  ) is True,
                                  retryable=data.get("retryable", False),
                                  retry_after=data.get("retry_after")) from exc
            except PeerAuthenticationError as exc:
                raise Undelivered("bad_sender") from exc
            except (TimeoutError, TransportError, OSError, ProtocolError) as exc:
                raise Undelivered("unreachable", outcome_unknown=_unsent_method.get() is None,
                                  retryable=True) from exc
            except Undelivered:
                raise
            except Exception as exc:
                # Local callbacks and remote Internal error have the same delivery semantics.
                raise Undelivered("internal_error", outcome_unknown=True) from exc
            finally:
                _unsent_method.reset(token)

        task = asyncio.create_task(run(), name="opa-delivery")
        self._outgoing.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if not self._running:
                raise Undelivered("transport_stopped", outcome_unknown=True) from None
            raise
        finally:
            self._outgoing.discard(task)

    async def _invoke(self, peer, method, params):
        if method == "opa.ping":
            return {"node": self.config.node, "versions": [VERSION]}
        if method == "opa.deliver":
            try:
                wait_ms = wait_window(params.get("wait_ms", 15000))
            except ValueError:
                raise application_error("invalid_message") from None
            msg = params.get("message")
            if not isinstance(msg, dict):
                raise application_error("invalid_message")
            wait_ms = wait_ms if msg.get("kind") == "request" else 0
            return check_receipt(await self.handler.on_incoming(
                source=peer, message=msg, wait_ms=wait_ms, mode="deliver"))
        if method == "opa.task.sync":
            if not check_task(params.get("task")) or type(params.get("after_seq")) is not int or params["after_seq"] < 0:
                raise application_error("invalid_message")
            return await self.handler.handle_task_sync(peer_node=peer.node, task=params["task"],
                                                        after_seq=params["after_seq"])
        if method == "opa.file.get":
            if not isinstance(params.get("ref"), str) or not params["ref"]:
                raise application_error("invalid_message")
            return await self.handler.handle_file_get(peer_node=peer.node, ref=params["ref"])
        raise RPCError(-32601, "Method not found")

    async def _serve_rpc(self, peer, raw):
        rpc_id = None
        task = asyncio.current_task()
        tracked = False
        try:
            try:
                envelope = decode(raw)
            except (ValueError, UnicodeError):
                raise RPCError(-32700, "Parse error") from None
            if (not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0"
                    or not isinstance(envelope.get("method"), str)):
                raise RPCError(-32600, "Invalid Request")
            if "id" not in envelope:
                return None  # Notifications have no business side effects.
            if type(envelope["id"]) not in (str, int):
                raise RPCError(-32600, "Invalid id")
            rpc_id = envelope["id"]
            method, params = envelope["method"], envelope.get("params", {})
            if not isinstance(params, dict):
                raise RPCError(-32602, "Invalid params")
            if not self._running or len(self._incoming) >= self.config.max_inflight:
                raise application_error("busy", retryable=True, retry_after=1)
            self._incoming.add(task)
            tracked = True
            self._record("receive_request", rpc_id, method, peer.node)
            wait = params.get("wait_ms", 15000) if method == "opa.deliver" else 0
            budget = (wait / 1000 if type(wait) is int and 0 <= wait <= 30000 else 0) + self.config.rpc_grace_s
            async with asyncio.timeout(budget):
                # Recheck registry policy even when a TLS/WS connection is reused.
                verified = await self._authenticate_rpc(peer)
                if verified != peer.node:
                    raise application_error("bad_sender")
                result = await self._invoke(replace(peer, request_id=str(rpc_id)), method, params)
            if not isinstance(result, dict):
                raise TypeError("Service must return an object")
            response = {"jsonrpc": "2.0", "id": rpc_id, "result": result}
            limit = self.config.max_file_response_bytes if method == "opa.file.get" else self.config.max_message_bytes
            if len(encode(response).encode()) > limit:
                raise ProtocolError("Response exceeds size limit after Service processing")
        except RPCError as exc:
            response = {"jsonrpc": "2.0", "id": rpc_id, "error": exc.as_dict()}
        except Undelivered as exc:
            error = application_error(exc.reason, retryable=exc.retryable, retry_after=exc.retry_after)
            error.data["outcome_unknown"] = exc.outcome_unknown
            response = {"jsonrpc": "2.0", "id": rpc_id, "error": error.as_dict()}
        except TimeoutError:
            response = {"jsonrpc": "2.0", "id": rpc_id,
                        "error": application_error("unreachable", retryable=True).as_dict()}
        except Exception:
            response = {"jsonrpc": "2.0", "id": rpc_id,
                        "error": RPCError(-32603, "Internal error").as_dict()}
        finally:
            if tracked:
                self._incoming.discard(task)
        self._record("send_response", rpc_id, peer=peer.node)
        return response

    @property
    @abstractmethod
    def endpoint(self): ...

    @abstractmethod
    async def _start_io(self): ...

    @abstractmethod
    async def _stop_io(self): ...

    @abstractmethod
    async def _request_peer(self, *, route, method, params, timeout_s): ...
