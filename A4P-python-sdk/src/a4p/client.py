"""HTTP A4P client."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import urllib.error
import urllib.request
from dataclasses import is_dataclass
from typing import Any, cast

from a4p.types import (
    IntentAuthorizationRequest,
    IntentAuthorizationResponse,
    IntentMandate,
    IntentToken,
    OperationAuthorizationChallenge,
    OperationAuthorizationCompletionRequest,
    OperationAuthorizationRequest,
    OperationAuthorizationResult,
    OperationMandate,
    TokenVerificationRequest,
    TokenVerificationResponse,
    VerificationResult,
    to_payload,
)


def default_a4p_base_url() -> str:
    return (os.getenv("A4P_SERVER_BASE_URL") or "http://127.0.0.1:8961").rstrip("/")


def default_a4p_timeout() -> float:
    raw = (os.getenv("A4P_HTTP_TIMEOUT_S") or "300").strip()
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 300.0


def _coerce_payload(value: Any) -> dict[str, Any]:
    payload = to_payload(value) if is_dataclass(value) else value
    return payload if isinstance(payload, dict) else {}


def _boolean_from_payload(
    payload: dict[str, Any], field: str, *, default: bool = False, required: bool = False,
) -> bool:
    """Reject non-booleans; only optional absent fields use the bool default."""
    if required and field not in payload:
        raise RuntimeError(f"A4P HTTP response field '{field}' must be a boolean")
    value = payload.get(field, default)
    if not isinstance(value, bool):
        raise RuntimeError(f"A4P HTTP response field '{field}' must be a boolean")
    return value


def _verification_result_from_payload(payload: Any) -> VerificationResult | None:
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise RuntimeError("A4P HTTP response field 'verificationResult' must be an object or null")
    return VerificationResult(
        valid=_boolean_from_payload(payload, "valid", default=False, required=True),
        reason=payload.get("reason"),
        code=payload.get("code"),
        matchedScope=payload.get("matchedScope") if isinstance(payload.get("matchedScope"), dict) else None,
    )


def _intent_mandate_from_payload(payload: Any) -> IntentMandate | None:
    return cast(IntentMandate, payload) if isinstance(payload, dict) else None


def _intent_token_from_payload(payload: Any) -> IntentToken | None:
    return cast(IntentToken, payload) if isinstance(payload, dict) else None


def _operation_mandate_from_payload(payload: Any) -> OperationMandate | None:
    return cast(OperationMandate, payload) if isinstance(payload, dict) else None


class A4PClient:
    """Small async HTTP client for A4P server endpoints."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float | None = None,
        registration_authorization: str | None = None,
        revocation_authorization: str | None = None,
    ) -> None:
        self.base_url = (base_url or default_a4p_base_url()).rstrip("/")
        self.timeout = timeout if timeout is not None else default_a4p_timeout()
        self._registration_authorization = registration_authorization
        self._revocation_authorization = revocation_authorization

    async def prepare_intent_authorization(
        self,
        request: IntentAuthorizationRequest | dict[str, Any],
    ) -> IntentAuthorizationResponse:
        payload = await self._post("/a4p/v1/intent-authorizations/prepare", _coerce_payload(request))
        return IntentAuthorizationResponse(
            mandate=_intent_mandate_from_payload(payload.get("mandate")),
            signingOptions=(
                payload.get("signingOptions") if isinstance(payload.get("signingOptions"), dict) else {}
            ),
            verificationResult=_verification_result_from_payload(payload.get("verificationResult")),
            approved=_boolean_from_payload(payload, "approved", default=False),
            rejectReason=payload.get("rejectReason"),
        )

    async def complete_intent_authorization(
        self,
        request: dict[str, Any],
    ) -> IntentAuthorizationResponse:
        payload = await self._post("/a4p/v1/intent-authorizations/complete", request)
        return IntentAuthorizationResponse(
            mandate=_intent_mandate_from_payload(payload.get("mandate")),
            intentToken=_intent_token_from_payload(payload.get("intentToken")),
            verificationResult=_verification_result_from_payload(payload.get("verificationResult")),
            approved=_boolean_from_payload(payload, "approved", default=False),
            rejectReason=payload.get("rejectReason"),
        )

    async def verify_intent_token(
        self,
        request: TokenVerificationRequest | dict[str, Any],
    ) -> TokenVerificationResponse:
        payload = await self._post("/a4p/v1/intent-tokens/verify", _coerce_payload(request))
        return TokenVerificationResponse(
            valid=_boolean_from_payload(payload, "valid", default=False, required=True),
            reason=payload.get("reason"),
            code=payload.get("code"),
            matchedScope=payload.get("matchedScope") if isinstance(payload.get("matchedScope"), dict) else None,
        )

    async def revoke_intent_token(self, request: dict[str, Any]) -> dict[str, Any]:
        """Revoke an intent token and/or all tokens issued under a mandate.

        The request must contain ``tokenId`` and/or ``mandateId`` and may
        include an optional human-readable ``reason``. The server requires
        deployment-provided revocation authentication when serving this route.
        """
        return await self._post("/a4p/v1/intent-tokens/revoke", request)

    async def prepare_operation_authorization(
        self,
        request: OperationAuthorizationRequest | dict[str, Any],
    ) -> OperationAuthorizationChallenge:
        payload = await self._post("/a4p/v1/operation-authorizations/prepare", _coerce_payload(request))
        return OperationAuthorizationChallenge(
            mandate=_operation_mandate_from_payload(payload.get("mandate")),
            signingOptions=(
                payload.get("signingOptions") if isinstance(payload.get("signingOptions"), dict) else {}
            ),
            verificationResult=_verification_result_from_payload(payload.get("verificationResult")),
            rejectReason=payload.get("rejectReason"),
        )

    async def complete_operation_authorization(
        self,
        request: OperationAuthorizationCompletionRequest | dict[str, Any],
    ) -> OperationAuthorizationResult:
        payload = await self._post("/a4p/v1/operation-authorizations/complete", _coerce_payload(request))
        return OperationAuthorizationResult(
            operationId=str(payload.get("operationId") or "") or None,
            verificationResult=_verification_result_from_payload(payload.get("verificationResult")),
            approved=_boolean_from_payload(payload, "approved", default=False),
            rejectReason=payload.get("rejectReason"),
        )

    async def register_ed25519_credential(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._post(
            "/a4p/v1/user-credentials/ed25519/register",
            request,
        )

    async def webauthn_registration_options(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._post("/a4p/v1/user-credentials/webauthn/register/options", request)

    async def verify_webauthn_registration(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._post("/a4p/v1/user-credentials/webauthn/register/verify", request)

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._post_sync, path, payload)

    def _post_sync(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        if path.startswith("/a4p/v1/user-credentials/") and self._registration_authorization:
            req.add_unredirected_header("Authorization", self._registration_authorization)
        if path == "/a4p/v1/intent-tokens/revoke" and self._revocation_authorization:
            req.add_unredirected_header("Authorization", self._revocation_authorization)
        try:
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read()
            except urllib.error.HTTPError as exc:
                with exc:
                    raw = exc.read().decode("utf-8", errors="replace")
                try:
                    error_payload = json.loads(raw)
                except json.JSONDecodeError:
                    error_payload = {"error": raw}
                raise RuntimeError(f"A4P HTTP {exc.code}: {error_payload}") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise RuntimeError(f"A4P HTTP request failed: {exc}") from exc
        try:
            raw = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RuntimeError("A4P HTTP response is not valid UTF-8") from exc
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            # A 2xx response from a non-A4P peer (proxy HTML, wrong port, ...)
            # must not surface json.JSONDecodeError from deep inside the client:
            # callers already handle the client's RuntimeError contract.
            raise RuntimeError(
                f"A4P HTTP response is not valid JSON: {raw[:200]!r}"
            ) from exc
        return parsed if isinstance(parsed, dict) else {}


__all__ = ["A4PClient", "default_a4p_base_url", "default_a4p_timeout"]
