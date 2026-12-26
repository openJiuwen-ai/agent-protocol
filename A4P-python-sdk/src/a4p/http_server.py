"""Minimal local HTTP server for A4P endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from a4p.errors import A4PProtocolError
from a4p.server import A4PServer
from a4p.types import to_payload


logger = logging.getLogger(__name__)

# Upper bound on a single request body; larger bodies are rejected with 413 so
# a malicious client cannot exhaust server memory.
MAX_BODY_SIZE = 1 * 1024 * 1024

# Request headers are read before the Content-Length cap can apply, so they
# need their own budget: without it a peer can allocate an unbounded amount of
# memory with well-formed header lines (the body cap only guards the body).
MAX_HEADER_LINE_SIZE = 8 * 1024
MAX_HEADER_SIZE = 64 * 1024
MAX_HEADER_COUNT = 100

# Request line: "METHOD SP TARGET SP VERSION" plus CRLF.
MAX_REQUEST_LINE_SIZE = 8 * 1024

# A peer that connects and then stalls mid-request (slowloris) holds a task and
# a file descriptor for as long as it likes: asyncio imposes no read timeout of
# its own. Every individual read below (one request/header line, or one body
# chunk of READ_CHUNK_SIZE) must therefore complete within this budget, so a
# client that keeps making progress is never cut off while a stalled one is
# dropped after the budget.
DEFAULT_READ_TIMEOUT_SECONDS = 10.0

# Body chunk granularity for the per-read idle timeout: a peer must deliver
# READ_CHUNK_SIZE bytes within the read timeout, which both bounds total time
# for a 1 MiB body and rules out a byte-at-a-time trickle.
BODY_READ_CHUNK_SIZE = 64 * 1024



class _PayloadTooLarge(Exception):
    """Raised when a request body exceeds :data:`MAX_BODY_SIZE`."""


class _BadRequest(Exception):
    """Raised when the peer sent a syntactically invalid or oversized request."""


@dataclass(frozen=True)
class _HTTPRequest:
    method: str
    path: str
    body: bytes
    authorization: str


def a4p_http_host() -> str:
    return (os.getenv("A4P_SERVER_HOST") or "127.0.0.1").strip()


def a4p_http_port() -> int:
    raw = (os.getenv("A4P_SERVER_PORT") or "").strip()
    if not raw:
        return 8961
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(f"A4P_SERVER_PORT must be an integer, got {raw!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"A4P_SERVER_PORT must be between 1 and 65535, got {port}")
    return port


def a4p_http_read_timeout() -> float:
    raw = (os.getenv("A4P_HTTP_READ_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_READ_TIMEOUT_SECONDS
    try:
        timeout = float(raw)
    except ValueError:
        raise ValueError(f"A4P_HTTP_READ_TIMEOUT_S must be a number, got {raw!r}") from None
    # float() happily accepts "inf", "nan" and overflowing literals such as
    # "1e400"; none of them are usable as a timeout ("inf" never fires, "nan"
    # fires immediately), so they must fail loudly instead of silently
    # disabling or collapsing the read budget.
    if not math.isfinite(timeout):
        raise ValueError(f"A4P_HTTP_READ_TIMEOUT_S must be finite, got {raw!r}")
    if timeout <= 0:
        raise ValueError(f"A4P_HTTP_READ_TIMEOUT_S must be positive, got {timeout}")
    return timeout


class A4PHTTPServer:
    """Serve A4P over HTTP with deployment-provided registration authentication."""

    def __init__(
        self,
        a4p_server: A4PServer,
        *,
        host: str | None = None,
        port: int | None = None,
        read_timeout_seconds: float | None = None,
        authenticate_registration: Callable[[str], Awaitable[str | None]] | None = None,
        authenticate_revocation: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> None:
        self.a4p_server = a4p_server
        self.host = host or a4p_http_host()
        self.port = a4p_http_port() if port is None else port
        self._authenticate_registration = authenticate_registration
        self._authenticate_revocation = authenticate_revocation
        self.read_timeout_seconds = (
            a4p_http_read_timeout() if read_timeout_seconds is None else float(read_timeout_seconds)
        )
        if not math.isfinite(self.read_timeout_seconds):
            raise ValueError(
                "read_timeout_seconds must be finite, "
                f"got {self.read_timeout_seconds!r}"
            )
        if self.read_timeout_seconds <= 0:
            raise ValueError(
                f"read_timeout_seconds must be positive, got {self.read_timeout_seconds}"
            )
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        if self._server is not None:
            return
        server = await asyncio.start_server(
            client_connected_cb=self._handle_client,
            host=self.host,
            port=self.port,
        )
        self._server = server
        sockets = server.sockets or []
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        logger.info("[A4PHTTPServer] started: http://%s:%s", self.host, self.port)

    async def stop(self) -> None:
        server = self._server
        if server is None:
            return
        self._server = None
        server.close()
        await server.wait_closed()
        logger.info("[A4PHTTPServer] stopped")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                request = await self._read_request(reader)
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning(
                    "[A4PHTTPServer] dropping client that stalled for more than %ss mid-request",
                    self.read_timeout_seconds,
                )
                return
            if request is None:
                return
            if request.method != "POST":
                await self._send_json(writer, 405, {"error": "method_not_allowed"})
                return
            try:
                payload = self._json_payload(request.body)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await self._send_json(
                    writer,
                    400,
                    {"error": "bad_request", "message": str(exc)},
                )
                return
            status, response = await self._dispatch(
                request.path, payload, authorization=request.authorization
            )
            await self._send_json(writer, status, response)
        except _PayloadTooLarge:
            await self._send_json(writer, 413, {"error": "payload_too_large"})
        except _BadRequest as exc:
            await self._send_json(writer, 400, {"error": "bad_request", "message": str(exc)})
        except Exception as exc:
            logger.exception("[A4PHTTPServer] request failed: %s", exc)
            await self._send_json(
                writer, 500, {"error": "internal_error", "message": "Internal Server Error"}
            )
        finally:
            writer.close()
            await writer.wait_closed()

    async def _read_line(self, reader: asyncio.StreamReader, too_long: str) -> bytes:
        """Read one CRLF-terminated line, bounded by the per-read timeout."""
        try:
            return await asyncio.wait_for(
                reader.readline(), timeout=self.read_timeout_seconds
            )
        except ValueError:  # line longer than the stream limit
            raise _BadRequest(too_long) from None

    async def _read_body(self, reader: asyncio.StreamReader, size: int) -> bytes:
        """Read exactly *size* bytes as chunks, each bounded by the read timeout.

        Bounding per chunk (instead of the whole body) keeps a legitimately slow
        upload alive while still cutting a peer that stops sending: every
        ``BODY_READ_CHUNK_SIZE`` bytes must arrive within the budget, so a
        byte-at-a-time trickle cannot hold the connection either.
        """
        chunks: list[bytes] = []
        remaining = size
        while remaining:
            wanted = min(remaining, BODY_READ_CHUNK_SIZE)
            try:
                chunk = await asyncio.wait_for(
                    reader.readexactly(wanted), timeout=self.read_timeout_seconds
                )
            except asyncio.IncompleteReadError:
                # A peer that declares Content-Length: N and then sends fewer
                # bytes before closing makes readexactly raise
                # IncompleteReadError.  That is neither _PayloadTooLarge nor
                # _BadRequest, so it used to fall through to the generic
                # handler: a 500 that echoed the exception text back to the
                # peer.  Report it as a malformed request instead.
                raise _BadRequest("incomplete body") from None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    async def _read_request(self, reader: asyncio.StreamReader) -> _HTTPRequest | None:
        first_line = await self._read_line(reader, "request line too long")
        if not first_line:
            return None
        parts = first_line.decode("iso-8859-1").strip().split(maxsplit=2)
        if len(parts) != 3:
            # "GET\r\n" / "GET /" / an empty line from a proxy must be a 400,
            # not an unpacking ValueError that surfaces as a 500 leaking the
            # exception text back to the peer.
            raise _BadRequest("malformed request line")
        if len(first_line) > MAX_REQUEST_LINE_SIZE:
            raise _BadRequest("request line too long")
        method, path, _version = parts
        headers = await self._read_headers(reader)
        if "transfer-encoding" in headers:
            raise _BadRequest("Transfer-Encoding is not supported")
        raw_length = headers.get("content-length")
        try:
            body_size = int(raw_length) if raw_length is not None else 0
        except ValueError:
            raise _BadRequest("invalid Content-Length") from None
        if body_size < 0:
            raise _BadRequest("invalid Content-Length")
        if body_size > MAX_BODY_SIZE:
            raise _PayloadTooLarge
        if body_size:
            body = await self._read_body(reader, body_size)
        else:
            body = b"{}"
        return _HTTPRequest(
            method=method.upper(),
            path=path,
            body=body,
            authorization=headers.get("authorization", ""),
        )

    async def _read_headers(self, reader: asyncio.StreamReader) -> dict[str, str]:
        headers: dict[str, str] = {}
        total = 0
        count = 0
        while True:
            raw = await self._read_line(reader, "request headers too long")
            if raw in {b"", b"\n", b"\r\n"}:
                return headers
            if len(raw) > MAX_HEADER_LINE_SIZE:
                raise _BadRequest("request header line too long")
            total += len(raw)
            if total > MAX_HEADER_SIZE:
                raise _BadRequest("request headers too large")
            count += 1
            if count > MAX_HEADER_COUNT:
                raise _BadRequest("too many request headers")
            name, has_separator, value = raw.decode("iso-8859-1").partition(":")
            if has_separator:
                name = name.strip().lower()
                if name == "content-length" and name in headers:
                    raise _BadRequest("duplicate Content-Length")
                if name == "authorization" and name in headers:
                    raise _BadRequest("duplicate Authorization")
                headers[name] = value.strip()

    @staticmethod
    def _json_payload(body: bytes) -> dict[str, Any]:
        decoded = json.loads(body.decode("utf-8") or "{}")
        if not isinstance(decoded, dict):
            raise _BadRequest("request body must be a JSON object")
        return decoded

    async def _dispatch(
        self, path: str, payload: dict[str, Any], *, authorization: str = ""
    ) -> tuple[int, dict[str, Any]]:
        try:
            return await self._dispatch_checked(path, payload, authorization)
        except A4PProtocolError as exc:
            return exc.http_status, {
                "error": exc.code,
                "message": str(exc),
            }
        except ValueError as exc:
            return 400, {"error": "bad_request", "message": str(exc)}

    async def _register(
        self,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        payload: dict[str, Any],
        authorization: str,
    ) -> tuple[int, dict[str, Any]]:
        user_id = None
        if self._authenticate_registration is not None and authorization:
            try:
                authentication = asyncio.ensure_future(
                    self._authenticate_registration(authorization)
                )
                authentication.add_done_callback(self._finish_authentication)
                try:
                    # Bound the connection's wait even if the callback delays
                    # cancellation while cleaning up an external request.
                    user_id = await asyncio.wait_for(
                        asyncio.shield(authentication), timeout=self.read_timeout_seconds
                    )
                finally:
                    if not authentication.done():
                        authentication.cancel()
            except (asyncio.TimeoutError, TimeoutError):
                return 503, {"error": "registration_authentication_timeout"}
            except Exception:
                # An authenticator error may contain credentials from the request.
                raise RuntimeError("Registration authenticator failed") from None
        if not isinstance(user_id, str) or not user_id:
            return 401, {"error": "registration_authentication_required"}

        requested_user_id = payload.get("userId")
        if not isinstance(requested_user_id, str) or not requested_user_id.strip():
            raise ValueError("userId must be a non-empty string")
        if requested_user_id != requested_user_id.strip():
            raise ValueError("userId must not have leading or trailing whitespace")
        if requested_user_id != user_id:
            return 403, {"error": "registration_user_mismatch"}

        # The credential store can block on a cross-process lock.
        return 200, await asyncio.to_thread(handler, payload)

    @staticmethod
    def _finish_authentication(authentication: asyncio.Future[str | None]) -> None:
        if not authentication.cancelled():
            # Retrieve exceptions even if the request timed out before the
            # callback finished. Its exception may contain credentials.
            authentication.exception()

    async def _authenticate_for_revocation(self, authorization: str) -> tuple[bool, int, Any]:
        principal = None
        if self._authenticate_revocation is not None and authorization:
            try:
                authentication = asyncio.ensure_future(
                    self._authenticate_revocation(authorization)
                )
                authentication.add_done_callback(self._finish_authentication)
                try:
                    principal = await asyncio.wait_for(
                        asyncio.shield(authentication), timeout=self.read_timeout_seconds
                    )
                finally:
                    if not authentication.done():
                        authentication.cancel()
            except (asyncio.TimeoutError, TimeoutError):
                return False, 503, {"error": "revocation_authentication_timeout"}
            except Exception:
                raise RuntimeError("Revocation authenticator failed") from None
        if not isinstance(principal, str) or not principal:
            return False, 401, {"error": "revocation_authentication_required"}
        return True, 200, principal

    async def _revoke(self, payload: dict[str, Any], authorization: str) -> tuple[int, dict[str, Any]]:
        ok, status, principal = await self._authenticate_for_revocation(authorization)
        if not ok:
            return status, principal
        token_id = payload.get("tokenId")
        mandate_id = payload.get("mandateId")
        if token_id is None and mandate_id is None:
            raise ValueError("tokenId or mandateId is required")
        if token_id is not None and (not isinstance(token_id, str) or not token_id.strip()):
            raise ValueError("tokenId must be a non-empty string")
        if mandate_id is not None and (not isinstance(mandate_id, str) or not mandate_id.strip()):
            raise ValueError("mandateId must be a non-empty string")
        reason = payload.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError("reason must be a string")
        response: dict[str, Any] = {"revoked": True}
        if token_id is not None:
            response["token"] = await asyncio.to_thread(
                self.a4p_server.revoke_intent_token, token_id.strip(), reason=reason, by=principal
            )
        if mandate_id is not None:
            response["mandate"] = await asyncio.to_thread(
                self.a4p_server.revoke_intent_mandate, mandate_id.strip(), reason=reason, by=principal
            )
        return 200, response

    async def _dispatch_checked(
        self, path: str, payload: dict[str, Any], authorization: str
    ) -> tuple[int, dict[str, Any]]:
        if path == "/a4p/v1/user-credentials/ed25519/register":
            return await self._register(
                self.a4p_server.register_ed25519_credential, payload, authorization
            )
        if path == "/a4p/v1/user-credentials/webauthn/register/options":
            return await self._register(
                self.a4p_server.webauthn_registration_options, payload, authorization
            )
        if path == "/a4p/v1/user-credentials/webauthn/register/verify":
            return await self._register(
                self.a4p_server.verify_webauthn_registration, payload, authorization
            )
        if path == "/a4p/v1/intent-authorizations/prepare":
            return 200, to_payload(await self.a4p_server.prepare_intent_authorization(payload))
        if path == "/a4p/v1/intent-authorizations/complete":
            return 200, to_payload(await self.a4p_server.complete_intent_authorization(payload))
        if path == "/a4p/v1/intent-tokens/verify":
            return 200, to_payload(await self.a4p_server.verify_intent_token(payload))
        if path == "/a4p/v1/intent-tokens/revoke":
            return await self._revoke(payload, authorization)
        if path == "/a4p/v1/operation-authorizations/prepare":
            return 200, to_payload(await self.a4p_server.prepare_operation_authorization(payload))
        if path == "/a4p/v1/operation-authorizations/complete":
            return 200, to_payload(await self.a4p_server.complete_operation_authorization(payload))
        return 404, {"error": "not_found"}

    @staticmethod
    async def _send_json(writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]) -> None:
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            409: "Conflict",
            413: "Payload Too Large",
            500: "Internal Server Error",
            503: "Service Unavailable",
        }.get(status, "OK")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        challenge = "WWW-Authenticate: Bearer\r\n" if status == 401 else ""
        writer.write(
            (
                f"HTTP/1.1 {status} {reason}\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"{challenge}"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            + body
        )
        await writer.drain()


__all__ = ["A4PHTTPServer", "a4p_http_host", "a4p_http_port", "a4p_http_read_timeout"]
