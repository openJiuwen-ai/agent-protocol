"""A4P Server orchestration for intent authorization."""

from __future__ import annotations

import asyncio
import calendar
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from time import monotonic
from typing import Any

from a4p.authorization_common import error_code, mandate_matches_pending, payload
from a4p.errors import IntentPendingCapacityError, UserCredentialNotRegisteredError
from a4p.intent.mandate import (
    IntentDisplayTextRenderer,
    create_intent_mandate,
    normalize_intent_mandate,
    normalize_intent_scope,
    verify_intent_mandate,
)
from a4p.intent.token import issue_intent_token, verify_intent_token
from a4p.intent.usage_store import A4PIntentTokenUsageStore, IntentTokenUsageStoreError
from a4p.mandate_security import mandate_identifier
from a4p.policy import (
    PolicyEvaluationContext,
    PolicyEvaluator,
    decision_code,
    evaluate_policy,
)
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
    agent_id: str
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
        policy_evaluator: PolicyEvaluator | None = None,
    ) -> None:
        self.server_id = server_id
        self.display_text_renderer = display_text_renderer
        self.require_user_signature = require_user_signature
        self.user_signature_method = user_signature_method
        self.token_usage_store = token_usage_store
        self.policy_evaluator = policy_evaluator
        self._pending: dict[str, _PendingIntent] = {}
        # Lookup, admission, pruning and completion claims share one lock
        # because completion verifies and consumes pending entries in a worker.
        self._completions_in_flight: set[str] = set()
        self._pending_lock = threading.Lock()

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
            decision = evaluate_policy(
                self.policy_evaluator,
                PolicyEvaluationContext(
                    stage="prepare",
                    authorization_type="intent",
                    agent_id=agent_id,
                    user_id=user_id,
                    actions=deepcopy(
                        intent.get("actions") if isinstance(intent.get("actions"), list) else []
                    ),
                    intent=deepcopy(intent),
                    request=deepcopy(request_payload),
                ),
            )
            if not decision.allowed:
                reason = decision.reason or "Policy denied authorization"
                return IntentAuthorizationResponse(
                    approved=False,
                    rejectReason=reason,
                    verificationResult=VerificationResult.fail(reason, decision_code(decision)),
                )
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
        pending = _PendingIntent(
            mandate, server, agent_id, user_id, mandate_deadline, pending_deadline
        )
        with self._pending_lock:
            now = time.time()
            elapsed = monotonic()
            self._prune_expired(now, elapsed)
            if pending.is_expired(now=now, elapsed=elapsed):
                return self._expired_response()
            if len(self._pending) >= MAX_PENDING_INTENT_AUTHORIZATIONS:
                raise IntentPendingCapacityError()
            self._pending[mandate_id] = pending
        return IntentAuthorizationResponse(
            mandate=mandate,
            signingOptions=signing_options,
            approved=False,
        )

    async def complete(self, request: dict[str, Any]) -> IntentAuthorizationResponse:
        signed_mandate = request.get("signedMandate") if isinstance(request.get("signedMandate"), dict) else None
        if signed_mandate is None:
            return IntentAuthorizationResponse(
                approved=False,
                rejectReason="signedMandate missing",
                verificationResult=VerificationResult.fail("signedMandate missing", "MANDATE_INVALID"),
            )
        try:
            mandate_id = mandate_identifier(signed_mandate)
        except ValueError as exc:
            return IntentAuthorizationResponse(
                approved=False,
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), "MANDATE_INVALID"),
            )
        with self._pending_lock:
            self._prune_expired(time.time(), monotonic())
            pending = self._pending.get(mandate_id)
            already_completing = mandate_id in self._completions_in_flight
            if pending is not None and not already_completing:
                self._completions_in_flight.add(mandate_id)
        if pending is None:
            return IntentAuthorizationResponse(
                approved=False,
                rejectReason=f"No pending intent authorization: {mandate_id}",
                verificationResult=VerificationResult.fail("No pending intent authorization", "AUTHORIZATION_NOT_PENDING"),
            )
        if already_completing:
            # The previous request for this mandate is still verifying: issuing
            # a second token would break the one-authorization-one-token rule.
            return IntentAuthorizationResponse(
                approved=False,
                rejectReason=f"Intent authorization is already being completed: {mandate_id}",
                verificationResult=VerificationResult.fail(
                    "Intent authorization completion already in progress",
                    "AUTHORIZATION_NOT_PENDING",
                ),
            )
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
        return await asyncio.shield(completion)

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
        mandate_intent = mandate.get("intent") if isinstance(mandate.get("intent"), dict) else {}
        decision = evaluate_policy(
            self.policy_evaluator,
            PolicyEvaluationContext(
                stage="complete",
                authorization_type="intent",
                agent_id=pending.agent_id,
                user_id=pending.user_id,
                actions=deepcopy(
                    mandate_intent.get("actions")
                    if isinstance(mandate_intent.get("actions"), list)
                    else []
                ),
                intent=deepcopy(mandate_intent),
                request=deepcopy({"signedMandate": signed_mandate}),
            ),
        )
        if not decision.allowed:
            reason = decision.reason or "Policy denied authorization"
            return IntentAuthorizationResponse(
                mandate=mandate,
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, decision_code(decision)),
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
            self._pending.pop(mandate_id)
        token = issue_intent_token(
            signed_mandate,
            user_id=pending.user_id,
            verified_mandate=True,
        )
        return IntentAuthorizationResponse(
            mandate=signed_mandate,
            intentToken=token,
            approved=True,
            verificationResult=VerificationResult.ok(),
        )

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
            return TokenVerificationResponse(valid=False, reason=reason, code=error_code(reason, "TOKEN"))
        try:
            consumed, usage_or_reason = self._consume_token_usage(token)
        except IntentTokenUsageStoreError:
            return TokenVerificationResponse(
                valid=False,
                reason="Intent token usage store unavailable",
                code="TOKEN_USAGE_STORE_ERROR",
            )
        if not consumed:
            return TokenVerificationResponse(
                valid=False,
                reason=usage_or_reason,
                code="TOKEN_USAGE_EXCEEDED",
            )
        usage = usage_or_reason if isinstance(usage_or_reason, dict) else {}
        return TokenVerificationResponse(
            valid=True,
            matchedScope={
                "action": expected.get("action"),
                "params": expected.get("params") if isinstance(expected.get("params"), dict) else {},
                **usage,
            },
        )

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
        consumed, executions_used = self.token_usage_store.consume(
            token_id=token_id,
            max_executions=max_executions,
            expire_at_epoch=expire_at_epoch,
        )
        if not consumed:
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
