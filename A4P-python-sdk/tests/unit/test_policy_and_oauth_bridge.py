from __future__ import annotations

import asyncio
import base64
import json
import urllib.error
import urllib.parse

import pytest

from a4p import PolicyDecision, PolicyEvaluationContext, approve_user_mandate
from a4p.integrations import OAuthIntrospectionAuthenticator
from tests.support import ExplicitEd25519A4PServer as A4PServer


INTENT_REQUEST = {
    "agentId": "agent-1",
    "userId": "user-1",
    "intent": {"actions": [{"name": "delete_note", "params": {"note_id": "*"}}]},
    "validitySeconds": 60,
}
OPERATION = {"action": "delete_note", "params": {"note_id": "note-1", "amount": "100"}}
OPERATION_REQUEST = {
    "agentId": "agent-1",
    "userId": "user-1",
    "operation": OPERATION,
    "validitySeconds": 60,
}


def test_policy_denied_on_intent_prepare_does_not_create_pending() -> None:
    seen: list[PolicyEvaluationContext] = []

    def evaluator(context: PolicyEvaluationContext) -> PolicyDecision:
        seen.append(context)
        return PolicyDecision(allowed=False, reason="blocked by risk policy", code="RISK_DENIED")

    async def run() -> None:
        server = A4PServer(require_user_signature=False, policy_evaluator=evaluator)
        response = await server.prepare_intent_authorization(INTENT_REQUEST)
        assert response.approved is False
        assert response.mandate is None
        assert response.rejectReason == "blocked by risk policy"
        assert response.verificationResult is not None
        assert response.verificationResult.code == "RISK_DENIED"
        assert len(server._intent._pending) == 0

    asyncio.run(run())
    assert len(seen) == 1
    assert seen[0].stage == "prepare"
    assert seen[0].authorization_type == "intent"
    assert seen[0].agent_id == "agent-1"
    assert seen[0].actions[0]["name"] == "delete_note"


def test_policy_confirmation_required_on_operation_prepare() -> None:
    def evaluator(context: PolicyEvaluationContext) -> dict[str, object]:
        assert context.action == "delete_note"
        assert context.params == {"note_id": "note-1", "amount": "100"}
        return {
            "allowed": False,
            "reason": "manager approval required",
            "requireConfirmation": True,
        }

    async def run() -> None:
        server = A4PServer(require_user_signature=False, policy_evaluator=evaluator)
        response = await server.prepare_operation_authorization(OPERATION_REQUEST)
        assert response.mandate is None
        assert response.rejectReason == "manager approval required"
        assert response.verificationResult is not None
        assert response.verificationResult.code == "POLICY_CONFIRMATION_REQUIRED"
        assert len(server._operation._pending) == 0

    asyncio.run(run())


def test_policy_complete_denial_keeps_pending_and_can_retry() -> None:
    stages: list[str] = []
    complete_calls = 0

    agents: list[str] = []

    def evaluator(context: PolicyEvaluationContext) -> bool | PolicyDecision:
        nonlocal complete_calls
        stages.append(context.stage)
        agents.append(context.agent_id)
        if context.stage == "prepare":
            return True
        complete_calls += 1
        if complete_calls == 1:
            return PolicyDecision(allowed=False, reason="temporary freeze")
        return True

    async def run() -> None:
        server = A4PServer(require_user_signature=False, policy_evaluator=evaluator)
        prepared = await server.prepare_intent_authorization(INTENT_REQUEST)
        assert prepared.mandate is not None
        signed = approve_user_mandate(prepared.mandate)

        rejected = await server.complete_intent_authorization({"signedMandate": signed})
        assert rejected.approved is False
        assert rejected.rejectReason == "temporary freeze"
        assert rejected.verificationResult is not None
        assert rejected.verificationResult.code == "POLICY_DENIED"
        assert len(server._intent._pending) == 1

        approved = await server.complete_intent_authorization({"signedMandate": signed})
        assert approved.approved is True
        assert approved.intentToken is not None

    asyncio.run(run())
    assert stages == ["prepare", "complete", "complete"]
    assert agents == ["agent-1", "agent-1", "agent-1"]


def test_policy_complete_denial_on_operation_keeps_pending() -> None:
    complete_calls = 0

    def evaluator(context: PolicyEvaluationContext) -> bool:
        nonlocal complete_calls
        if context.stage == "prepare":
            return True
        complete_calls += 1
        return complete_calls != 1

    async def run() -> None:
        server = A4PServer(require_user_signature=False, policy_evaluator=evaluator)
        prepared = await server.prepare_operation_authorization(OPERATION_REQUEST)
        assert prepared.mandate is not None
        signed = approve_user_mandate(prepared.mandate)

        rejected = await server.complete_operation_authorization(
            {"signedMandate": signed, "operation": OPERATION}
        )
        assert rejected.approved is False
        assert rejected.verificationResult.code == "POLICY_DENIED"
        assert len(server._operation._pending) == 1

        approved = await server.complete_operation_authorization(
            {"signedMandate": signed, "operation": OPERATION}
        )
        assert approved.approved is True

    asyncio.run(run())


def test_policy_evaluator_exception_fails_closed() -> None:
    def evaluator(context: PolicyEvaluationContext) -> bool:
        raise RuntimeError("policy backend unavailable")

    async def run() -> None:
        server = A4PServer(require_user_signature=False, policy_evaluator=evaluator)
        response = await server.prepare_intent_authorization(INTENT_REQUEST)
        assert response.approved is False
        assert response.verificationResult is not None
        assert response.verificationResult.code == "POLICY_EVALUATOR_ERROR"
        assert len(server._intent._pending) == 0

    asyncio.run(run())


class _FakeOpener:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.captured = {}

    def open(self, request, timeout=None):
        self.captured["url"] = request.full_url
        self.captured["headers"] = dict(request.header_items())
        self.captured["data"] = request.data.decode("ascii")
        self.captured["timeout"] = timeout
        if self.error is not None:
            raise self.error
        return self.result


class _FakeIntrospectionResponse:
    def __init__(self, payload: object, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def __enter__(self) -> "_FakeIntrospectionResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def test_oauth_introspection_authenticator_active_token() -> None:
    authenticator = OAuthIntrospectionAuthenticator(
        "https://auth.example.com/introspect",
        client_id="client",
        client_secret="secret",
        required_scopes="openid profile",
        required_audience="a4p",
        timeout_seconds=2.5,
    )
    opener = _FakeOpener(result=_FakeIntrospectionResponse({
        "active": True,
        "sub": "user-1",
        "scope": "openid profile",
        "aud": ["a4p"],
    }))
    authenticator._opener = opener

    user_id = asyncio.run(authenticator("Bearer access-token-1"))

    assert user_id == "user-1"
    assert opener.captured["url"] == "https://auth.example.com/introspect"
    assert "token=access-token-1" in str(opener.captured["data"])
    assert opener.captured["timeout"] == 2.5
    expected_basic = base64.b64encode(b"client:secret").decode("ascii")
    assert opener.captured["headers"]["Authorization"] == f"Basic {expected_basic}"


@pytest.mark.parametrize(
    "payload",
    [
        {"active": False, "sub": "user-1"},
        {"active": True, "sub": "user-1", "scope": "profile"},
        {"active": True, "sub": "user-1", "scope": "openid", "aud": "other"},
        {"active": True, "sub": "", "scope": "openid", "aud": "a4p"},
    ],
)
def test_oauth_introspection_authenticator_rejects_unusable_token(
    payload: dict[str, object]
) -> None:
    authenticator = OAuthIntrospectionAuthenticator(
        "https://auth.example.com/introspect",
        required_scopes=["openid"],
        required_audience="a4p",
    )
    authenticator._opener = _FakeOpener(result=_FakeIntrospectionResponse(payload))
    assert asyncio.run(authenticator("Bearer token")) is None


def test_oauth_introspection_authenticator_fails_closed() -> None:
    authenticator = OAuthIntrospectionAuthenticator("https://auth.example.com/introspect")
    authenticator._opener = _FakeOpener(error=urllib.error.URLError("network down"))
    assert asyncio.run(authenticator("Bearer token")) is None
    assert asyncio.run(authenticator("Basic abc")) is None
    assert asyncio.run(authenticator("")) is None


def test_oauth_introspection_redirect_response_is_not_followed() -> None:
    from a4p.integrations.oauth_introspection import _NoRedirectHandler

    handler = _NoRedirectHandler()
    assert handler.redirect_request(None, None, 302, "Found", {}, "http://evil") is None


def test_oauth_introspection_url_requires_https_or_loopback_opt_in() -> None:
    with pytest.raises(ValueError, match="must use https"):
        OAuthIntrospectionAuthenticator("http://auth.example.com/introspect")
    with pytest.raises(ValueError, match="client_id is required"):
        OAuthIntrospectionAuthenticator(
            "https://auth.example.com/introspect", client_secret="secret"
        )
    authenticator = OAuthIntrospectionAuthenticator(
        "http://127.0.0.1:8080/introspect", allow_insecure_http=True
    )
    assert authenticator.introspection_url == "http://127.0.0.1:8080/introspect"

def test_oauth_introspection_basic_auth_encodes_client_credentials() -> None:
    authenticator = OAuthIntrospectionAuthenticator(
        "https://auth.example.com/introspect",
        client_id="client+id",
        client_secret="abc+def/ghi= %",
    )
    opener = _FakeOpener(result=_FakeIntrospectionResponse({"active": True, "sub": "user-1"}))
    authenticator._opener = opener

    assert asyncio.run(authenticator("Bearer token")) == "user-1"
    raw = b"client%2Bid:abc%2Bdef%2Fghi%3D+%25"
    expected = "Basic " + base64.b64encode(raw).decode("ascii")
    assert opener.captured["headers"]["Authorization"] == expected


def test_oauth_introspection_public_client_sends_client_id_in_form() -> None:
    authenticator = OAuthIntrospectionAuthenticator(
        "https://auth.example.com/introspect",
        client_id="public+client",
    )
    opener = _FakeOpener(result=_FakeIntrospectionResponse({"active": True, "sub": "user-2"}))
    authenticator._opener = opener

    assert asyncio.run(authenticator("Bearer token")) == "user-2"
    assert "Authorization" not in opener.captured["headers"]
    form = dict(urllib.parse.parse_qsl(opener.captured["data"]))
    assert form["client_id"] == "public+client"
    assert form["token"] == "token"
