from __future__ import annotations

import asyncio
import json
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from a4p import A4PClient, InMemoryCredentialStore
from a4p.intent import service as intent_service
from a4p.user_signature.ed25519 import RegisteredEd25519Method, ed25519_public_jwk
from a4p.user_signature.webauthn import WebAuthnSignatureMethod
from a4p.http_server import A4PHTTPServer, a4p_http_port
from tests.http_support import read_http_response
from tests.support import ExplicitEd25519A4PServer as A4PServer
from tests.support import sign_user_mandate


async def _raw_http_request(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    response = await read_http_response(reader)
    writer.close()
    await writer.wait_closed()
    return response


async def _authenticate_test_registration(authorization: str) -> str | None:
    return {
        "Bearer registration-1": "user-1",
        "Bearer registration-2": "user-2",
        "Bearer registration-3": "user-3",
    }.get(authorization)


def test_http_intent_prepare_returns_503_when_pending_is_full(monkeypatch) -> None:
    monkeypatch.setattr(intent_service, "MAX_PENDING_INTENT_AUTHORIZATIONS", 1)
    body = json.dumps({
        "agentId": "agent-1",
        "userId": "user-1",
        "intent": {"actions": [{"name": "read_note", "params": {}}]},
    }).encode("utf-8")
    request = (
        b"POST /a4p/v1/intent-authorizations/prepare HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        + body
    )

    async def run() -> None:
        server = A4PHTTPServer(
            A4PServer(require_user_signature=False), host="127.0.0.1", port=0
        )
        await server.start()
        try:
            first = await _raw_http_request(server.port, request)
            assert first.startswith(b"HTTP/1.1 200 OK")
            second = await _raw_http_request(server.port, request)
            headers, response = second.split(b"\r\n\r\n", 1)
            assert headers.startswith(b"HTTP/1.1 503 Service Unavailable")
            assert json.loads(response)["error"] == "INTENT_PENDING_LIMIT_REACHED"
        finally:
            await server.stop()

    asyncio.run(run())


def test_dispatch_returns_404_for_unknown_path() -> None:
    """HTTP 分发器收到未知路径时，应返回 404 状态码和 not_found 错误。"""
    server = A4PHTTPServer(object())  # type: ignore[arg-type]

    status, payload = asyncio.run(server._dispatch("/missing", {}))

    assert status == 404
    assert payload == {"error": "not_found"}


def test_credential_endpoints_do_not_block_the_event_loop() -> None:
    """凭据端点必须在线程里跑：等 credential store 锁时不能卡住事件循环。

    另一个进程持锁时，注册/验签会阻塞到 ``LOCK_TIMEOUT_SECONDS``；若直接在
    事件循环上同步调用，健康检查和其他连接都会一起停摆。这里用一个慢的同步
    handler 证明分发期间事件循环仍能推进（0.05s 的 sleep 先于 0.2s 的 handler 返回）。
    """

    class SlowCredentialServer:
        def register_ed25519_credential(self, payload):  # noqa: ANN001, ANN201
            time.sleep(0.2)
            return {"registered": True}

    server = A4PHTTPServer(
        SlowCredentialServer(),  # type: ignore[arg-type]
        authenticate_registration=_authenticate_test_registration,
    )

    async def run() -> None:
        dispatch = asyncio.create_task(
            server._dispatch(
                "/a4p/v1/user-credentials/ed25519/register",
                {"userId": "user-1"},
                authorization="Bearer registration-1",
            )
        )
        await asyncio.sleep(0.05)
        assert not dispatch.done(), "凭据处理仍在事件循环上同步执行"
        assert await dispatch == (200, {"registered": True})

    asyncio.run(run())


def test_a4p_http_port_rejects_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """A4P_SERVER_PORT 配置为非整数时，端口解析应抛出明确的 ValueError。"""
    monkeypatch.setenv("A4P_SERVER_PORT", "not-a-port")

    with pytest.raises(ValueError, match="A4P_SERVER_PORT must be an integer"):
        a4p_http_port()


def test_a4p_http_port_uses_default_when_unset() -> None:
    """未配置 A4P_SERVER_PORT 时，HTTP 服务应使用默认端口 8961。"""
    assert a4p_http_port() == 8961


def test_http_prepare_complete_operation_endpoint() -> None:
    """通过 HTTP 接口准备并完成已签名的操作授权时，应返回批准结果和对应的 operationId。"""
    async def run() -> None:
        server = A4PHTTPServer(
            A4PServer(server_id="local://test"), host="127.0.0.1", port=0
        )
        prepare_status, prepared = await server._dispatch(
            "/a4p/v1/operation-authorizations/prepare",
            {
                "agentId": "agent-1",
                "userId": "user-1",
                "operation": {"action": "delete_note", "params": {"note_id": "note-1"}},
                "validitySeconds": 60,
            },
        )
        signed = sign_user_mandate(prepared["mandate"])
        complete_status, completed = await server._dispatch(
            "/a4p/v1/operation-authorizations/complete",
            {
                "signedMandate": signed,
                "operation": {"action": "delete_note", "params": {"note_id": "note-1"}},
            },
        )

        assert prepare_status == 200
        assert complete_status == 200
        assert completed["approved"] is True
        assert completed["operationId"] == signed["operationId"]
        assert "signedMandate" not in completed

    asyncio.run(run())


def test_http_verify_intent_token_consumes_execution_policy_quota() -> None:
    """通过 HTTP 连续验证受单次执行策略约束的 intent token 时，首次应成功且再次使用应返回配额耗尽错误。"""
    async def run() -> None:
        server = A4PHTTPServer(
            A4PServer(server_id="local://test"), host="127.0.0.1", port=0
        )
        prepare_status, prepared = await server._dispatch(
            "/a4p/v1/intent-authorizations/prepare",
            {
                "agentId": "agent-1",
                "userId": "user-1",
                "intent": {
                    "actions": [{"name": "delete_note", "params": {"note_id": "*"}}],
                    "executionPolicy": {"maxExecutions": 1},
                },
                "validitySeconds": 60,
            },
        )
        signed = sign_user_mandate(prepared["mandate"])
        complete_status, completed = await server._dispatch(
            "/a4p/v1/intent-authorizations/complete",
            {"signedMandate": signed},
        )
        first_status, first = await server._dispatch(
            "/a4p/v1/intent-tokens/verify",
            {
                "token": completed["intentToken"],
                "expected": {"action": "delete_note", "params": {"note_id": "note-1"}},
            },
        )
        second_status, second = await server._dispatch(
            "/a4p/v1/intent-tokens/verify",
            {
                "token": completed["intentToken"],
                "expected": {"action": "delete_note", "params": {"note_id": "note-2"}},
            },
        )

        assert prepare_status == 200
        assert complete_status == 200
        assert first_status == 200
        assert second_status == 200
        assert first["valid"] is True
        assert first["matchedScope"]["usage"]["executionsUsed"] == 1
        assert second["valid"] is False
        assert second["code"] == "TOKEN_USAGE_EXCEEDED"

    asyncio.run(run())


def test_a4p_client_uses_real_http_server_for_public_authorization_apis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4P 客户端连接真实本地 HTTP 服务时，应完成公开授权与凭据注册 API 调用并正确映射协议错误。"""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    async def run() -> None:
        http_server = A4PHTTPServer(
            A4PServer(server_id="local://http-client-test"),
            host="127.0.0.1",
            port=0,
            authenticate_registration=_authenticate_test_registration,
        )
        assert http_server.port == 0
        await http_server.start()
        client = A4PClient(
            base_url=f"http://127.0.0.1:{http_server.port}/",
            timeout=2,
            registration_authorization="Bearer registration-2",
        )
        try:
            operation_prepared = await client.prepare_operation_authorization(
                {
                    "agentId": "agent-1",
                    "userId": "user-1",
                    "operation": {
                        "action": "delete_note",
                        "params": {"note_id": "note-1"},
                    },
                    "validitySeconds": 60,
                }
            )
            operation_signed = sign_user_mandate(operation_prepared.mandate)
            operation_completed = await client.complete_operation_authorization(
                {
                    "signedMandate": operation_signed,
                    "operation": {
                        "action": "delete_note",
                        "params": {"note_id": "note-1"},
                    },
                }
            )

            intent_prepared = await client.prepare_intent_authorization(
                {
                    "agentId": "agent-1",
                    "userId": "user-1",
                    "intent": {
                        "actions": [
                            {
                                "name": "delete_note",
                                "params": {"note_id": "*"},
                            }
                        ]
                    },
                    "validitySeconds": 60,
                }
            )
            intent_signed = sign_user_mandate(intent_prepared.mandate)
            intent_completed = await client.complete_intent_authorization(
                {"signedMandate": intent_signed}
            )
            token_verified = await client.verify_intent_token(
                {
                    "token": intent_completed.intentToken,
                    "expected": {
                        "action": "delete_note",
                        "params": {"note_id": "note-2"},
                    },
                }
            )
            registered_public_key = ed25519_public_jwk(
                Ed25519PrivateKey.generate()
            )
            registration = await client.register_ed25519_credential(
                {
                    "userId": "user-2",
                    "publicKey": registered_public_key,
                }
            )

            assert operation_completed.approved is True
            assert operation_completed.operationId == operation_signed["operationId"]
            assert intent_completed.approved is True
            assert token_verified.valid is True
            assert registration["created"] is True
            assert registration["credential"]["credentialId"].startswith(
                "cred_"
            )

            other_client = A4PClient(
                base_url=client.base_url, timeout=2,
                registration_authorization="Bearer registration-3",
            )
            with pytest.raises(RuntimeError, match="A4P HTTP 400.*bad_request"):
                await other_client.register_ed25519_credential(
                    {
                        "userId": "user-3",
                        "publicKey": {
                            "kty": "OKP",
                            "crv": "Ed25519",
                            "x": "invalid",
                        },
                    }
                )
            with pytest.raises(
                RuntimeError,
                match="A4P HTTP 409.*CREDENTIAL_KEY_CONFLICT",
            ):
                await other_client.register_ed25519_credential(
                    {
                        "userId": "user-3",
                        "publicKey": registered_public_key,
                    }
                )
            with pytest.raises(
                RuntimeError,
                match="A4P HTTP 409.*SIGNATURE_METHOD_NOT_ENABLED",
            ):
                await client.webauthn_registration_options({"userId": "user-2"})

            await http_server.start()
        finally:
            await http_server.stop()
            await http_server.stop()

    asyncio.run(run())


def test_real_http_server_returns_protocol_error_statuses() -> None:
    """真实 HTTP 服务收到不支持的方法、非法 JSON 或未知路径时，应分别返回 405、400 和 404。"""
    async def run() -> None:
        http_server = A4PHTTPServer(
            A4PServer(server_id="local://http-status-test"),
            host="127.0.0.1",
            port=0,
        )
        await http_server.start()
        try:
            get_response = await _raw_http_request(
                http_server.port,
                b"GET /missing HTTP/1.1\r\nHost: localhost\r\n\r\n",
            )
            invalid_json_response = await _raw_http_request(
                http_server.port,
                (
                    b"POST /a4p/v1/intent-authorizations/prepare HTTP/1.1\r\n"
                    b"Host: localhost\r\nContent-Length: 1\r\n\r\n{"
                ),
            )
            missing_response = await _raw_http_request(
                http_server.port,
                (
                    b"POST /missing HTTP/1.1\r\nHost: localhost\r\n"
                    b"Content-Length: 2\r\n\r\n{}"
                ),
            )

            assert get_response.startswith(b"HTTP/1.1 405 Method Not Allowed")
            assert invalid_json_response.startswith(b"HTTP/1.1 400 Bad Request")
            assert missing_response.startswith(b"HTTP/1.1 404 Not Found")
        finally:
            await http_server.stop()

    asyncio.run(run())


def test_http_ed25519_registration_requires_authenticated_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    store = InMemoryCredentialStore()
    server = A4PServer(user_signature_method=RegisteredEd25519Method(store))
    request = {
        "userId": "user-1",
        "publicKey": ed25519_public_jwk(Ed25519PrivateKey.generate()),
    }

    async def run() -> None:
        http_server = A4PHTTPServer(server, host="127.0.0.1", port=0)
        await http_server.start()
        try:
            client = A4PClient(base_url=f"http://127.0.0.1:{http_server.port}", timeout=2)
            with pytest.raises(RuntimeError, match="A4P HTTP 401.*registration_authentication_required") as error:
                await client.register_ed25519_credential(request)
            assert error.value.__cause__.headers["WWW-Authenticate"] == "Bearer"
        finally:
            await http_server.stop()
        assert store.list_for_user("user-1") == []

        http_server = A4PHTTPServer(
            server, host="127.0.0.1", port=0,
            authenticate_registration=_authenticate_test_registration,
        )
        await http_server.start()
        try:
            base_url = f"http://127.0.0.1:{http_server.port}"
            invalid = A4PClient(base_url=base_url, registration_authorization="Bearer invalid")
            with pytest.raises(RuntimeError, match="A4P HTTP 401.*registration_authentication_required"):
                await invalid.register_ed25519_credential(request)
            other = A4PClient(base_url=base_url, registration_authorization="Bearer registration-2")
            with pytest.raises(RuntimeError, match="A4P HTTP 403.*registration_user_mismatch"):
                await other.register_ed25519_credential(request)
            assert store.list_for_user("user-1") == []

            client = A4PClient(base_url=base_url, registration_authorization="Bearer registration-1")
            with pytest.raises(RuntimeError, match="A4P HTTP 400.*leading or trailing whitespace"):
                await client.register_ed25519_credential(
                    {
                        **request,
                        "userId": " user-1 ",
                        "publicKey": ed25519_public_jwk(Ed25519PrivateKey.generate()),
                    }
                )
            assert store.list_for_user(" user-1 ") == []

            registration = await client.register_ed25519_credential(request)
            assert registration["created"] is True
            assert len(store.list_for_user("user-1")) == 1
            with pytest.raises(RuntimeError, match="A4P HTTP 403.*registration_user_mismatch"):
                await other.register_ed25519_credential(
                    {**request, "publicKey": ed25519_public_jwk(Ed25519PrivateKey.generate())}
                )
            assert len(store.list_for_user("user-1")) == 1
        finally:
            await http_server.stop()

    asyncio.run(run())


def test_http_rejects_duplicate_authorization_headers() -> None:
    authentication_calls: list[str] = []

    async def authenticate_registration(authorization: str) -> str | None:
        authentication_calls.append(authorization)
        return "user-1"

    body = b'{"userId":"user-1"}'

    async def run() -> bytes:
        server = A4PHTTPServer(
            A4PServer(),
            host="127.0.0.1",
            port=0,
            authenticate_registration=authenticate_registration,
        )
        await server.start()
        try:
            return await _raw_http_request(
                server.port,
                b"POST /a4p/v1/user-credentials/ed25519/register HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Authorization: Bearer first\r\n"
                b"Authorization: Bearer second\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body,
            )
        finally:
            await server.stop()

    headers, payload = asyncio.run(run()).split(b"\r\n\r\n", 1)
    assert headers.startswith(b"HTTP/1.1 400 Bad Request")
    assert json.loads(payload)["message"] == "duplicate Authorization"
    assert authentication_calls == []


def test_http_registration_authenticator_exception_is_sanitized(
    caplog: pytest.LogCaptureFixture,
) -> None:
    internal_error = "identity provider secret response"

    async def authenticate_registration(authorization: str) -> str | None:
        raise RuntimeError(internal_error)

    body = b'{"userId":"user-1"}'

    async def run() -> bytes:
        server = A4PHTTPServer(
            A4PServer(),
            host="127.0.0.1",
            port=0,
            authenticate_registration=authenticate_registration,
        )
        await server.start()
        try:
            return await _raw_http_request(
                server.port,
                b"POST /a4p/v1/user-credentials/ed25519/register HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Authorization: Bearer registration-1\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body,
            )
        finally:
            await server.stop()

    headers, payload = asyncio.run(run()).split(b"\r\n\r\n", 1)
    assert headers.startswith(b"HTTP/1.1 500 Internal Server Error")
    assert json.loads(payload) == {
        "error": "internal_error",
        "message": "Internal Server Error",
    }
    assert internal_error not in payload.decode("utf-8")
    assert internal_error not in caplog.text
    assert "Registration authenticator failed" in caplog.text


def test_registration_authentication_timeout_closes_connection() -> None:
    async def run() -> None:
        cancelled = asyncio.Event()
        release_authenticator = asyncio.Event()
        finished = asyncio.Event()

        async def authenticate_registration(authorization: str) -> str | None:
            if authorization == "Bearer slow-test":
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release_authenticator.wait()
                    finished.set()
            return "user-1"

        store = InMemoryCredentialStore()
        server = A4PHTTPServer(
            A4PServer(user_signature_method=RegisteredEd25519Method(store)),
            host="127.0.0.1",
            port=0,
            read_timeout_seconds=0.1,
            authenticate_registration=authenticate_registration,
        )
        body = json.dumps({
            "userId": "user-1",
            "publicKey": ed25519_public_jwk(Ed25519PrivateKey.generate()),
        }).encode("utf-8")

        async def register(authorization: str) -> bytes:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            try:
                writer.write(
                    b"POST /a4p/v1/user-credentials/ed25519/register HTTP/1.1\r\n"
                    b"Host: localhost\r\n"
                    + f"Authorization: {authorization}\r\n".encode("ascii")
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
                await writer.drain()
                return await asyncio.wait_for(reader.read(), timeout=2)
            finally:
                writer.close()
                await writer.wait_closed()

        await server.start()
        try:
            response = await register("Bearer slow-test")
            headers, payload = response.split(b"\r\n\r\n", 1)
            assert headers.startswith(b"HTTP/1.1 503 Service Unavailable")
            assert json.loads(payload)["error"] == "registration_authentication_timeout"
            await asyncio.wait_for(cancelled.wait(), timeout=1)
            assert not finished.is_set()

            release_authenticator.set()
            await asyncio.wait_for(finished.wait(), timeout=1)
            assert store.list_for_user("user-1") == []

            response = await register("Bearer fresh-test")
            headers, payload = response.split(b"\r\n\r\n", 1)
            assert headers.startswith(b"HTTP/1.1 200 OK")
            assert json.loads(payload)["created"] is True
            assert len(store.list_for_user("user-1")) == 1
        finally:
            release_authenticator.set()
            await server.stop()

    asyncio.run(run())


def test_http_500_keeps_unexpected_exception_details_in_server_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    internal_error = "SQLite failed to open /internal/example.sqlite3"
    server = A4PServer()

    def fail_registration(request: dict) -> dict:
        raise RuntimeError(internal_error)

    monkeypatch.setattr(server, "register_ed25519_credential", fail_registration)
    http_server = A4PHTTPServer(
        server, host="127.0.0.1", port=0,
        authenticate_registration=_authenticate_test_registration,
    )

    async def run() -> bytes:
        await http_server.start()
        try:
            return await _raw_http_request(
                http_server.port,
                b"POST /a4p/v1/user-credentials/ed25519/register HTTP/1.1\r\n"
                b"Host: localhost\r\nAuthorization: Bearer registration-1\r\n"
                b'Content-Length: 19\r\n\r\n{"userId":"user-1"}',
            )
        finally:
            await http_server.stop()

    headers, body = asyncio.run(run()).split(b"\r\n\r\n", 1)
    assert headers.startswith(b"HTTP/1.1 500 Internal Server Error")
    assert json.loads(body) == {"error": "internal_error", "message": "Internal Server Error"}
    assert internal_error in caplog.text


@pytest.mark.parametrize(
    "credential",
    [
        {},
        {
            "id": "Y3JlZA",
            "rawId": "Y3JlZA",
            "type": "public-key",
            "response": {"clientDataJSON": "", "attestationObject": ""},
        },
    ],
    ids=["missing-fields", "malformed-client-data"],
)
def test_http_rejects_malformed_webauthn_registration(
    monkeypatch: pytest.MonkeyPatch, credential: dict
) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    store = InMemoryCredentialStore()
    server = A4PServer(user_signature_method=WebAuthnSignatureMethod(store))
    http_server = A4PHTTPServer(
        server, host="127.0.0.1", port=0,
        authenticate_registration=_authenticate_test_registration,
    )

    async def run() -> None:
        await http_server.start()
        try:
            base_url = f"http://127.0.0.1:{http_server.port}"
            client = A4PClient(
                base_url=base_url, timeout=2,
                registration_authorization="Bearer registration-1",
            )
            anonymous = A4PClient(base_url=base_url, timeout=2)
            other = A4PClient(
                base_url=base_url, timeout=2,
                registration_authorization="Bearer registration-2",
            )
            with pytest.raises(RuntimeError, match="A4P HTTP 401.*registration_authentication_required"):
                await anonymous.webauthn_registration_options({"userId": "user-1"})
            with pytest.raises(RuntimeError, match="A4P HTTP 403.*registration_user_mismatch"):
                await other.webauthn_registration_options({"userId": "user-1"})
            options = await client.webauthn_registration_options({"userId": "user-1"})
            payload = {
                "userId": "user-1",
                "registrationRequestId": options["registrationRequestId"],
                "credential": credential,
            }
            with pytest.raises(RuntimeError, match="A4P HTTP 401.*registration_authentication_required"):
                await anonymous.verify_webauthn_registration(payload)
            with pytest.raises(RuntimeError, match="A4P HTTP 403.*registration_user_mismatch"):
                await other.verify_webauthn_registration(payload)
            with pytest.raises(
                RuntimeError, match="A4P HTTP 400.*bad_request.*Invalid WebAuthn registration credential"
            ):
                await client.verify_webauthn_registration(payload)
            with pytest.raises(
                RuntimeError, match="A4P HTTP 400.*No WebAuthn registration challenge"
            ):
                await client.verify_webauthn_registration(payload)
        finally:
            await http_server.stop()

    asyncio.run(run())
    assert store.list_for_user("user-1") == []


@pytest.mark.parametrize("body", [b"[]", b'"token"', b"123", b"true", b"null"])
def test_http_token_verification_rejects_non_object_json(body: bytes) -> None:
    """非对象请求应返回 400，而不是被当作无效 token。"""
    async def run() -> None:
        http_server = A4PHTTPServer(
            A4PServer(server_id="local://http-status-test"),
            host="127.0.0.1",
            port=0,
        )
        await http_server.start()
        try:
            response = await _raw_http_request(
                http_server.port,
                b"POST /a4p/v1/intent-tokens/verify HTTP/1.1\r\n"
                b"Host: localhost\r\nContent-Length: %d\r\n\r\n" % len(body) + body,
            )
            headers, _, payload = response.partition(b"\r\n\r\n")
            assert headers.startswith(b"HTTP/1.1 400 Bad Request")
            assert json.loads(payload)["error"] == "bad_request"
        finally:
            await http_server.stop()

    asyncio.run(run())
