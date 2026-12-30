"""A4P Server orchestration for intent authorization."""

from __future__ import annotations

import asyncio
import calendar
import inspect
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from time import monotonic
from typing import Any

from a4p.audit import A4PAuditSink
from a4p.authorization_common import error_code, mandate_matches_pending, payload
from a4p.errors import (
    IntentAuditError,
    IntentPendingCapacityError,
    IntentTokenRevocationError,
    UserCredentialNotRegisteredError,
)
from a4p.intent.mandate import (
    IntentDisplayTextRenderer,
    create_intent_mandate,
    normalize_intent_mandate,
    normalize_intent_scope,
    verify_intent_mandate,
)
from a4p.intent.token import issue_intent_token, verify_intent_token
from a4p.intent.usage_store import (
    A4PIntentTokenUsageStore,
    IntentTokenRevocationStoreError,
    IntentTokenUsageStoreError,
)
from a4p.mandate_security import mandate_identifier
from a4p.types import (
    IntentAuthorizationRequest,
    IntentAuthorizationResponse,
    IntentMandate,
    TokenVerificationRequest,
    TokenVerificationResponse,
    VerificationResult,
)
from a4p.user_signature import A4PUserSignatureMethod


MAX_PENDING_INTENT_AUTHORIZATIONS = 128
MAX_PENDING_INTENT_AGE_SECONDS = 600


@dataclass(frozen=True)
class _PendingIntent:
    mandate: IntentMandate
    server: str
    user_id: str
    mandate_deadline: int
    pending_deadline: float

    def is_expired(self, *, now: float, elapsed: float) -> bool:
        return now >= self.mandate_deadline or elapsed >= self.pending_deadline


class IntentAuthorizationService:
    """Prepare and complete intent mandates, then verify issued tokens."""

    def __init__(
        self,
        *,
        server_id: str,
        display_text_renderer: IntentDisplayTextRenderer | None,
        require_user_signature: bool,
        user_signature_method: A4PUserSignatureMethod | None,
        token_usage_store: A4PIntentTokenUsageStore,
        audit_sink: A4PAuditSink | None = None,
    ) -> None:
        self.server_id = server_id
        self.display_text_renderer = display_text_renderer
        self.require_user_signature = require_user_signature
        self.user_signature_method = user_signature_method
        self.token_usage_store = token_usage_store
        self.audit_sink = audit_sink
        self._pending: dict[str, _PendingIntent] = {}
        # Lookup, admission, pruning and completion claims share one lock
        # because completion verifies and consumes pending entries in a worker.
        self._completions_in_flight: set[str] = set()
        self._pending_lock = threading.Lock()

    def _audit(self, event: str, **fields: Any) -> None:
        if self.audit_sink is None:
            return
        record = {
            "event": event,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            **{key: value for key, value in fields.items() if value is not None},
        }
        try:
            self.audit_sink.record(record)
        except IntentAuditError:
            raise
        except Exception:
            raise IntentAuditError() from None

    @staticmethod
    def _params_hash(params: Any) -> str:
        serialized = json.dumps(params if isinstance(params, dict) else {}, sort_keys=True,
                                ensure_ascii=False, default=str)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def _audit_completion(self, mandate_id: str, result: IntentAuthorizationResponse) -> None:
        verification = result.verificationResult
        token_id = str(result.intentToken.get("tokenId") or "") if isinstance(result.intentToken, dict) else None
        self._audit(
            "intent.complete",
            mandateId=mandate_id,
            approved=bool(result.approved),
            tokenId=token_id,
            code=verification.code if verification is not None else None,
            reason=result.rejectReason or (verification.reason if verification is not None else None),
        )

    def _audit_verify(
        self,
        token: dict[str, Any],
        expected: dict[str, Any],
        response: TokenVerificationResponse,
    ) -> None:
        result_code = response.code or ("TOKEN_VERIFIED" if response.valid else None)
        self._audit(
            "intent.verify",
            tokenId=str(token.get("tokenId") or ""),
            mandateId=str(token.get("mandateId") or ""),
            action=expected.get("action"),
            paramsHash=self._params_hash(expected.get("params")),
            valid=bool(response.valid),
            code=result_code,
            reason=response.reason,
        )

    async def prepare(
        self,
        request: IntentAuthorizationRequest | dict[str, Any],
    ) -> IntentAuthorizationResponse:
        request_payload = payload(request)
        intent = request_payload.get("intent") if isinstance(request_payload.get("intent"), dict) else {}
        try:
            agent_id = str(request_payload.get("agentId") or "").strip()
            if not agent_id:
                raise ValueError("agentId missing")
            user_id = str(request_payload.get("userId") or "").strip()
            if not user_id:
                raise ValueError("userId missing")
            validity_raw = request_payload.get("validitySeconds")
            if validity_raw is None:
                validity_seconds = 3600
            elif isinstance(validity_raw, bool) or not isinstance(validity_raw, int) or validity_raw <= 0:
                raise ValueError("validitySeconds must be a positive integer")
            else:
                validity_seconds = validity_raw
            if "executionPolicy" in intent and intent.get("executionPolicy") is None:
                raise ValueError("executionPolicy must include maxExecutions")
            server = str(request_payload.get("server") or self.server_id)
            pending_deadline = monotonic() + MAX_PENDING_INTENT_AGE_SECONDS
            mandate = create_intent_mandate(
                server=server,
                agent_id=agent_id,
                actions=intent.get("actions"),
                execution_policy=intent.get("executionPolicy") if "executionPolicy" in intent else None,
                validity_seconds=validity_seconds,
                agent_public_key=request_payload.get("agentPublicKey") if isinstance(request_payload.get("agentPublicKey"), dict) else None,
                require_user_signature=self.require_user_signature,
                user_signature_method=(
                    self.user_signature_method.signature_method
                    if self.user_signature_method is not None
                    else None
                ),
                user_signature_method_policy=(
                    self.user_signature_method.method_policy()
                    if self.user_signature_method is not None
                    else None
                ),
                display_text_renderer=self.display_text_renderer,
            )
            mandate_id = mandate_identifier(mandate)
            mandate_deadline = calendar.timegm(
                time.strptime(mandate["validTime"]["end"], "%Y-%m-%dT%H:%M:%SZ")
            )
            signing_options = (
                await asyncio.to_thread(
                    self.user_signature_method.signing_options,
                    user_id=user_id,
                    mandate=mandate,
                )
                if self.require_user_signature and self.user_signature_method is not None
                else {}
            )
        except UserCredentialNotRegisteredError as exc:
            return IntentAuthorizationResponse(
                approved=False,
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), exc.code),
            )
        except ValueError as exc:
            return IntentAuthorizationResponse(
                approved=False,
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), "MANDATE_INVALID"),
            )
        pending = _PendingIntent(mandate, server, user_id, mandate_deadline, pending_deadline)
        with self._pending_lock:
            now = time.time()
            elapsed = monotonic()
            self._prune_expired(now, elapsed)
            if pending.is_expired(now=now, elapsed=elapsed):
                return self._expired_response()
            if len(self._pending) >= MAX_PENDING_INTENT_AUTHORIZATIONS:
                raise IntentPendingCapacityError()
            self._pending[mandate_id] = pending
        try:
            self._audit("intent.prepare", mandateId=mandate_id, agentId=agent_id, userId=user_id)
        except Exception:
            with self._pending_lock:
                self._pending.pop(mandate_id, None)
            raise
        return IntentAuthorizationResponse(
            mandate=mandate,
            signingOptions=signing_options,
            approved=False,
        )

    async def complete(self, request: dict[str, Any]) -> IntentAuthorizationResponse:
        signed_mandate = request.get("signedMandate") if isinstance(request.get("signedMandate"), dict) else None
        if signed_mandate is None:
            result = IntentAuthorizationResponse(
                approved=False,
                rejectReason="signedMandate missing",
                verificationResult=VerificationResult.fail("signedMandate missing", "MANDATE_INVALID"),
            )
            self._audit_completion("", result)
            return result
        try:
            mandate_id = mandate_identifier(signed_mandate)
        except ValueError as exc:
            result = IntentAuthorizationResponse(
                approved=False,
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), "MANDATE_INVALID"),
            )
            self._audit_completion("", result)
            return result
        with self._pending_lock:
            self._prune_expired(time.time(), monotonic())
            pending = self._pending.get(mandate_id)
            already_completing = mandate_id in self._completions_in_flight
            if pending is not None and not already_completing:
                self._completions_in_flight.add(mandate_id)
        if pending is None:
            result = IntentAuthorizationResponse(
                approved=False,
                rejectReason=f"No pending intent authorization: {mandate_id}",
                verificationResult=VerificationResult.fail("No pending intent authorization", "AUTHORIZATION_NOT_PENDING"),
            )
            self._audit_completion(mandate_id, result)
            return result
        if already_completing:
            # The previous request for this mandate is still verifying: issuing
            # a second token would break the one-authorization-one-token rule.
            result = IntentAuthorizationResponse(
                approved=False,
                rejectReason=f"Intent authorization is already being completed: {mandate_id}",
                verificationResult=VerificationResult.fail(
                    "Intent authorization completion already in progress",
                    "AUTHORIZATION_NOT_PENDING",
                ),
            )
            self._audit_completion(mandate_id, result)
            return result
        # 验签会写回 WebAuthn signCount，而线程一旦跑起来就停不下来。把"验签 +
        # 提交结果"整体放进同一个工作线程，并只在它真正结束后释放完成占位：
        # 否则调用方取消后占位立刻释放，重试会用同一断言再验一次，这时计数已经
        # 被后台写过，克隆检测会把合法重试拒掉，授权却仍停在待完成状态。
        completion = asyncio.ensure_future(
            asyncio.to_thread(
                self._complete_claimed, mandate_id, signed_mandate, pending
            )
        )
        completion.add_done_callback(
            lambda finished: self._completion_finished(mandate_id, finished)
        )
        result = await asyncio.shield(completion)
        if not result.approved:
            self._audit_completion(mandate_id, result)
        return result

    def _completion_finished(
        self,
        mandate_id: str,
        completion: asyncio.Future[Any],
    ) -> None:
        with self._pending_lock:
            self._completions_in_flight.discard(mandate_id)
            pending = self._pending.get(mandate_id)
            if pending is not None and pending.is_expired(now=time.time(), elapsed=monotonic()):
                self._pending.pop(mandate_id)
        if not completion.cancelled():
            # 等待方可能已经取消，取走异常以免留下 "never retrieved" 警告。
            completion.exception()

    def _prune_expired(self, now: float, elapsed: float) -> None:
        """Reclaim expired entries with the pending lock held."""
        expired = [
            mandate_id
            for mandate_id, pending in self._pending.items()
            if pending.is_expired(now=now, elapsed=elapsed)
            and mandate_id not in self._completions_in_flight
        ]
        for mandate_id in expired:
            self._pending.pop(mandate_id)

    @staticmethod
    def _expired_response() -> IntentAuthorizationResponse:
        reason = "Pending intent authorization has expired"
        return IntentAuthorizationResponse(
            approved=False,
            rejectReason=reason,
            verificationResult=VerificationResult.fail(reason, "AUTHORIZATION_NOT_PENDING"),
        )

    def _complete_claimed(
        self,
        mandate_id: str,
        signed_mandate: dict[str, Any],
        pending: _PendingIntent,
    ) -> IntentAuthorizationResponse:
        # 本方法整体在工作线程里执行：验签之后的 commit（摘 pending、签发 token）
        # 必须紧跟着完成，不能在事件循环上另起一段，否则取消会让两者分裂。
        if pending.is_expired(now=time.time(), elapsed=monotonic()):
            return self._expired_response()
        mandate = pending.mandate
        if not mandate_matches_pending(
            signed_mandate,
            mandate,
            normalize=normalize_intent_mandate,
        ):
            reason = "Signed mandate does not match pending intent authorization"
            return IntentAuthorizationResponse(
                mandate=mandate,
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, "MANDATE_PENDING_MISMATCH"),
            )
        # Signature verification reaches the credential store, where a
        # cross-process file lock can wait for seconds; this runs off the
        # event loop precisely so that wait cannot stall other connections.
        valid, reason = verify_intent_mandate(
            signed_mandate,
            expected_server=pending.server,
            expected_user_id=pending.user_id,
            require_user_signature=self.require_user_signature,
            user_signature_method=self.user_signature_method,
        )
        if not valid:
            return IntentAuthorizationResponse(
                mandate=mandate,
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, error_code(reason, "MANDATE")),
            )
        with self._pending_lock:
            if pending.is_expired(now=time.time(), elapsed=monotonic()):
                return self._expired_response()
            token = issue_intent_token(
                signed_mandate,
                user_id=pending.user_id,
                verified_mandate=True,
            )
            self._register_token_mandate(token)
            result = IntentAuthorizationResponse(
                mandate=signed_mandate,
                intentToken=token,
                approved=True,
                verificationResult=VerificationResult.ok(),
            )
            # Audit before removing pending so an audit failure cannot lose the
            # approved authorization state (fail-closed with retryable pending).
            self._audit_completion(mandate_id, result)
            self._pending.pop(mandate_id)
            return result

    async def verify_token(
        self,
        request: TokenVerificationRequest | dict[str, Any],
    ) -> TokenVerificationResponse:
        request_payload = payload(request)
        token = request_payload.get("token") if isinstance(request_payload.get("token"), dict) else {}
        expected = request_payload.get("expected") if isinstance(request_payload.get("expected"), dict) else {}
        valid, reason = verify_intent_token(
            token,
            action=str(expected.get("action") or ""),
            params=expected.get("params") if isinstance(expected.get("params"), dict) else {},
            expected_agent_id=(str(expected.get("agentId")) if expected.get("agentId") is not None else None),
            expected_user_id=(str(expected.get("userId")) if expected.get("userId") is not None else None),
            expected_agent_key_id=(str(expected.get("agentKeyId")) if expected.get("agentKeyId") is not None else None),
        )
        if not valid:
            response = TokenVerificationResponse(valid=False, reason=reason, code=error_code(reason, "TOKEN"))
            self._audit_verify(token, expected, response)
            return response
        try:
            revoked = self._is_token_revoked(token)
        except IntentTokenRevocationStoreError:
            response = TokenVerificationResponse(
                valid=False,
                reason="Intent token revocation store unavailable",
                code="TOKEN_REVOCATION_STORE_ERROR",
            )
            self._audit_verify(token, expected, response)
            return response
        if revoked:
            response = TokenVerificationResponse(
                valid=False,
                reason="Intent token revoked",
                code="TOKEN_REVOKED",
            )
            self._audit_verify(token, expected, response)
            return response
        try:
            consumed, usage_or_reason = self._consume_token_usage(token)
        except IntentTokenRevocationStoreError:
            response = TokenVerificationResponse(
                valid=False,
                reason="Intent token revocation store unavailable",
                code="TOKEN_REVOCATION_STORE_ERROR",
            )
            self._audit_verify(token, expected, response)
            return response
        except IntentTokenUsageStoreError:
            response = TokenVerificationResponse(
                valid=False,
                reason="Intent token usage store unavailable",
                code="TOKEN_USAGE_STORE_ERROR",
            )
            self._audit_verify(token, expected, response)
            return response
        if not consumed:
            reason_text = str(usage_or_reason)
            response = TokenVerificationResponse(
                valid=False,
                reason=reason_text,
                code="TOKEN_REVOKED" if reason_text == "Token revoked" else "TOKEN_USAGE_EXCEEDED",
            )
            self._audit_verify(token, expected, response)
            return response
        usage = usage_or_reason if isinstance(usage_or_reason, dict) else {}
        response = TokenVerificationResponse(
            valid=True,
            matchedScope={
                "action": expected.get("action"),
                "params": expected.get("params") if isinstance(expected.get("params"), dict) else {},
                **usage,
            },
        )
        try:
            self._audit_verify(token, expected, response)
        except IntentAuditError:
            self._refund_token_usage(token)
            raise
        return response

    def _supports_revocation_mutation(self) -> bool:
        return (
            callable(getattr(self.token_usage_store, "revoke_token", None))
            and callable(getattr(self.token_usage_store, "revoke_mandate", None))
        )

    def _supports_revocation_query(self) -> bool:
        return (
            callable(getattr(self.token_usage_store, "is_revoked", None))
            or callable(getattr(self.token_usage_store, "get_revocation", None))
        )

    def _register_token_mandate(self, token: dict[str, Any]) -> None:
        register = getattr(self.token_usage_store, "register_token_mandate", None)
        if not callable(register):
            return
        token_id = str(token.get("tokenId") or "").strip()
        mandate_id = str(token.get("mandateId") or "").strip()
        if not token_id or not mandate_id:
            return
        try:
            register(token_id, mandate_id)
        except IntentTokenRevocationStoreError:
            raise
        except Exception as exc:
            raise IntentTokenRevocationStoreError(
                "Intent token revocation store unavailable"
            ) from exc

    def _is_token_revoked(self, token: dict[str, Any]) -> bool:
        checker = getattr(self.token_usage_store, "is_revoked", None)
        query = getattr(self.token_usage_store, "get_revocation", None)
        if not callable(checker) and not callable(query):
            if self._supports_revocation_mutation():
                raise IntentTokenRevocationStoreError(
                    "Intent token revocation store lacks query capability"
                )
            return False
        token_id = str(token.get("tokenId") or "").strip()
        mandate_id = str(token.get("mandateId") or "").strip()
        try:
            if callable(checker):
                return bool(checker(token_id=token_id or None, mandate_id=mandate_id or None))
            return query(token_id=token_id or None, mandate_id=mandate_id or None) is not None
        except IntentTokenRevocationStoreError:
            raise
        except Exception as exc:
            raise IntentTokenRevocationStoreError("Intent token revocation store unavailable") from exc

    def _get_revocation_store(self) -> Any:
        if not self._supports_revocation_mutation() or not self._supports_revocation_query():
            raise IntentTokenRevocationError(
                "Intent token revocation store lacks revoke/query capability"
            )
        return self.token_usage_store

    def revoke_token(self, token_id: str, *, reason: str = "", by: str | None = None) -> dict[str, Any]:
        store = self._get_revocation_store()
        try:
            result = store.revoke_token(token_id, reason=reason)
        except (IntentTokenRevocationStoreError, ValueError):
            raise
        except Exception as exc:
            raise IntentTokenRevocationStoreError("Intent token revocation store unavailable") from exc
        self._audit(
            "intent.revoke",
            scope="token",
            tokenId=result.get("tokenId"),
            mandateId=result.get("mandateId"),
            reason=result.get("reason"),
            revokedAt=result.get("revokedAt"),
            alreadyRevoked=result.get("alreadyRevoked"),
            revokedBy=by,
        )
        return result

    def revoke_mandate(self, mandate_id: str, *, reason: str = "", by: str | None = None) -> dict[str, Any]:
        store = self._get_revocation_store()
        try:
            result = store.revoke_mandate(mandate_id, reason=reason)
        except (IntentTokenRevocationStoreError, ValueError):
            raise
        except Exception as exc:
            raise IntentTokenRevocationStoreError("Intent token revocation store unavailable") from exc
        self._audit(
            "intent.revoke",
            scope="mandate",
            mandateId=result.get("mandateId"),
            reason=result.get("reason"),
            revokedAt=result.get("revokedAt"),
            alreadyRevoked=result.get("alreadyRevoked"),
            revokedBy=by,
        )
        return result

    def _refund_token_usage(self, token: dict[str, Any]) -> None:
        refund = getattr(self.token_usage_store, "refund_consumption", None)
        if not callable(refund):
            return
        token_id = str(token.get("tokenId") or "").strip()
        try:
            intent = normalize_intent_scope(token.get("intent"))
        except ValueError:
            return
        policy = intent.get("executionPolicy") if isinstance(intent.get("executionPolicy"), dict) else None
        if policy is None or not token_id:
            return
        expire_at = str(token.get("expireAt") or "").strip()
        try:
            expire_at_epoch = calendar.timegm(time.strptime(expire_at, "%Y-%m-%dT%H:%M:%SZ"))
            refund(
                token_id=token_id,
                max_executions=int(policy["maxExecutions"]),
                expire_at_epoch=expire_at_epoch,
            )
        except Exception:
            return

    def _consume_token_usage(self, token: dict[str, Any]) -> tuple[bool, dict[str, Any] | str]:
        token_id = str(token.get("tokenId") or "").strip()
        if not token_id:
            return False, "Token tokenId missing"
        try:
            intent = normalize_intent_scope(token.get("intent"))
        except ValueError as exc:
            return False, str(exc)
        policy = intent.get("executionPolicy") if isinstance(intent.get("executionPolicy"), dict) else None
        if policy is None:
            return True, {}

        max_executions = int(policy["maxExecutions"])
        expire_at = str(token.get("expireAt") or "").strip()
        try:
            expire_at_epoch = calendar.timegm(time.strptime(expire_at, "%Y-%m-%dT%H:%M:%SZ"))
        except ValueError as exc:
            raise IntentTokenUsageStoreError("Intent token expiration is invalid") from exc
        self._register_token_mandate(token)
        consume_kwargs: dict[str, Any] = {
            "token_id": token_id,
            "max_executions": max_executions,
            "expire_at_epoch": expire_at_epoch,
        }
        try:
            if "mandate_id" in inspect.signature(self.token_usage_store.consume).parameters:
                consume_kwargs["mandate_id"] = str(token.get("mandateId") or "").strip() or None
        except (TypeError, ValueError):
            pass
        consumed, executions_used = self.token_usage_store.consume(**consume_kwargs)
        if not consumed:
            if executions_used < 0:
                return False, "Token revoked"
            if executions_used <= 0:
                # The store only reports zero usage for an expired token; keep the
                # reason accurate instead of blaming the execution quota.
                return False, "Token expired"
            return False, "Token execution usage exceeded"
        return True, {
            "usage": {
                "executionsUsed": executions_used,
                "executionsLimit": max_executions,
            }
        }


__all__ = ["IntentAuthorizationService"]
