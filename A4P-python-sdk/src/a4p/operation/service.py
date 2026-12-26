"""A4P Server orchestration for one-time operation authorization."""

from __future__ import annotations

import asyncio
import calendar
import threading
import time
from copy import deepcopy
from typing import Any

from a4p.authorization_common import error_code, mandate_matches_pending, payload
from a4p.errors import UserCredentialNotRegisteredError
from a4p.mandate_security import mandate_identifier
from a4p.policy import (
    PolicyEvaluationContext,
    PolicyEvaluator,
    decision_code,
    evaluate_policy,
)
from a4p.operation.mandate import (
    OperationDisplayTextRenderer,
    create_operation_mandate,
    normalize_operation_mandate,
    verify_operation_mandate_for_completion,
)
from a4p.types import (
    OperationAuthorizationChallenge,
    OperationAuthorizationCompletionRequest,
    OperationAuthorizationRequest,
    OperationAuthorizationResult,
    VerificationResult,
)
from a4p.user_signature import A4PUserSignatureMethod


def _normalize_operation(operation: Any) -> dict[str, Any]:
    if not isinstance(operation, dict):
        raise ValueError("Operation must be an object")
    action = str(operation.get("action") or "").strip()
    if not action:
        raise ValueError("Operation action missing")
    params_raw = operation.get("params")
    if params_raw is None:
        params: dict[str, Any] = {}
    elif isinstance(params_raw, dict):
        params = deepcopy(params_raw)
    else:
        raise ValueError("Operation params must be an object")
    return {"action": action, "params": params}


class OperationAuthorizationService:
    """Prepare, validate, and consume one-time operation mandates."""

    def __init__(
        self,
        *,
        server_id: str,
        display_text_renderer: OperationDisplayTextRenderer | None,
        require_user_signature: bool,
        user_signature_method: A4PUserSignatureMethod | None,
        policy_evaluator: PolicyEvaluator | None = None,
    ) -> None:
        self.server_id = server_id
        self.display_text_renderer = display_text_renderer
        self.require_user_signature = require_user_signature
        self.user_signature_method = user_signature_method
        self.policy_evaluator = policy_evaluator
        self._pending: dict[str, dict[str, Any]] = {}
        # Verification now commits its result from a worker thread, so the
        # pending table is touched from two threads: prune iterates it while a
        # completion pops its entry.
        self._pending_lock = threading.Lock()
        # Completion verification runs in a worker thread; reserve the pending
        # operation so two concurrent requests cannot both be approved.
        self._completions_in_flight: set[str] = set()
        self._completions_lock = threading.Lock()

    async def prepare(
        self,
        request: OperationAuthorizationRequest | dict[str, Any],
    ) -> OperationAuthorizationChallenge:
        request_payload = payload(request)
        self._prune_expired()
        try:
            agent_id = str(request_payload.get("agentId") or "").strip()
            if not agent_id:
                raise ValueError("agentId missing")
            user_id = str(request_payload.get("userId") or "").strip()
            if not user_id:
                raise ValueError("userId missing")
            validity_raw = request_payload.get("validitySeconds")
            if validity_raw is None:
                validity_seconds = 300
            elif isinstance(validity_raw, bool) or not isinstance(validity_raw, int) or validity_raw <= 0:
                raise ValueError("validitySeconds must be a positive integer")
            else:
                validity_seconds = validity_raw
            operation = _normalize_operation(request_payload.get("operation"))
            decision = evaluate_policy(
                self.policy_evaluator,
                PolicyEvaluationContext(
                    stage="prepare",
                    authorization_type="operation",
                    agent_id=agent_id,
                    user_id=user_id,
                    action=operation["action"],
                    params=deepcopy(operation["params"]),
                    operation=deepcopy(operation),
                    request=deepcopy(request_payload),
                ),
            )
            if not decision.allowed:
                reason = decision.reason or "Policy denied authorization"
                return OperationAuthorizationChallenge(
                    rejectReason=reason,
                    verificationResult=VerificationResult.fail(reason, decision_code(decision)),
                )
            mandate = create_operation_mandate(
                operation=operation,
                server_url=str(request_payload.get("server") or self.server_id),
                agent_id=agent_id,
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
            operation_id = mandate_identifier(mandate)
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
            return OperationAuthorizationChallenge(
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), exc.code),
            )
        except ValueError as exc:
            return OperationAuthorizationChallenge(
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), "MANDATE_INVALID"),
            )
        expire_at_epoch = calendar.timegm(time.strptime(mandate["validTime"]["until"], "%Y-%m-%dT%H:%M:%SZ"))
        with self._pending_lock:
            self._pending[operation_id] = {
                "request": request_payload,
                "operation": operation,
                "mandate": mandate,
                "expireAtEpoch": expire_at_epoch,
            }
        return OperationAuthorizationChallenge(mandate=mandate, signingOptions=signing_options)

    async def complete(
        self,
        request: OperationAuthorizationCompletionRequest | dict[str, Any],
    ) -> OperationAuthorizationResult:
        self._prune_expired()
        request_payload = payload(request)
        signed_mandate = request_payload.get("signedMandate") if isinstance(request_payload.get("signedMandate"), dict) else None
        if signed_mandate is None:
            return OperationAuthorizationResult(
                approved=False,
                rejectReason="signedMandate missing",
                verificationResult=VerificationResult.fail("signedMandate missing", "MANDATE_INVALID"),
            )
        try:
            operation_id = mandate_identifier(signed_mandate)
        except ValueError as exc:
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), "MANDATE_INVALID"),
            )
        with self._pending_lock:
            pending = self._pending.get(operation_id)
        if pending is None:
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=f"No pending operation authorization: {operation_id}",
                verificationResult=VerificationResult.fail("No pending operation authorization", "AUTHORIZATION_NOT_PENDING"),
            )
        if not self._claim_completion(operation_id):
            # Another request is already verifying this one-time authorization.
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=f"Operation authorization is already being completed: {operation_id}",
                verificationResult=VerificationResult.fail(
                    "Operation authorization completion already in progress",
                    "AUTHORIZATION_NOT_PENDING",
                ),
            )
        # 与 intent 授权同因同解：验签写回 signCount 后不可回滚，把"验签 + 提交
        # 结果"整体放一个工作线程，占位只在后台真正结束时释放，避免调用方取消后
        # 重试再次进入验签、计数已推进却被当作克隆攻击拒绝。
        completion = asyncio.ensure_future(
            asyncio.to_thread(
                self._complete_claimed,
                operation_id,
                signed_mandate,
                request_payload,
                pending,
            )
        )
        completion.add_done_callback(
            lambda finished: self._completion_finished(operation_id, finished)
        )
        return await asyncio.shield(completion)

    def _completion_finished(
        self,
        operation_id: str,
        completion: asyncio.Future[Any],
    ) -> None:
        self._release_completion(operation_id)
        if not completion.cancelled():
            # 等待方可能已经取消，取走异常以免留下 "never retrieved" 警告。
            completion.exception()

    def _claim_completion(self, operation_id: str) -> bool:
        with self._completions_lock:
            if operation_id in self._completions_in_flight:
                return False
            self._completions_in_flight.add(operation_id)
            return True

    def _release_completion(self, operation_id: str) -> None:
        with self._completions_lock:
            self._completions_in_flight.discard(operation_id)

    def _complete_claimed(
        self,
        operation_id: str,
        signed_mandate: dict[str, Any],
        request_payload: dict[str, Any],
        pending: dict[str, Any],
    ) -> OperationAuthorizationResult:
        # 整体在工作线程里执行：验签与提交（摘 pending、返回 approved）必须连续，
        # 取消等待不能把它们拆成"计数已写回、授权仍待完成"的半截状态。
        mandate = pending["mandate"]
        prepared_request = pending["request"]
        prepared_operation = pending["operation"]
        try:
            current_operation = _normalize_operation(request_payload.get("operation"))
        except ValueError as exc:
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), "OPERATION_INVALID"),
            )
        if current_operation != prepared_operation:
            reason = "Current operation does not match pending operation authorization"
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, "OPERATION_PENDING_MISMATCH"),
            )
        if not mandate_matches_pending(
            signed_mandate,
            mandate,
            normalize=normalize_operation_mandate,
        ):
            reason = "Signed mandate does not match pending operation authorization"
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, "MANDATE_PENDING_MISMATCH"),
            )
        try:
            signed_operation = _normalize_operation(signed_mandate.get("operation"))
        except ValueError as exc:
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=str(exc),
                verificationResult=VerificationResult.fail(str(exc), "MANDATE_INVALID"),
            )
        if signed_operation != current_operation:
            reason = "Signed mandate operation does not match current operation"
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, "OPERATION_MANDATE_MISMATCH"),
            )
        decision = evaluate_policy(
            self.policy_evaluator,
            PolicyEvaluationContext(
                stage="complete",
                authorization_type="operation",
                agent_id=str(prepared_request.get("agentId") or "").strip(),
                user_id=str(prepared_request.get("userId") or "").strip(),
                action=current_operation["action"],
                params=deepcopy(current_operation["params"]),
                operation=deepcopy(current_operation),
                request=deepcopy(request_payload),
            ),
        )
        if not decision.allowed:
            reason = decision.reason or "Policy denied authorization"
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, decision_code(decision)),
            )
        # Verification reaches the credential store and may wait on its
        # cross-process lock; running the whole completion off the event loop
        # is also what keeps that wait from stalling other connections.
        valid, reason = verify_operation_mandate_for_completion(
            signed_mandate,
            expected=current_operation,
            expected_user_id=str(prepared_request.get("userId") or ""),
            require_user_signature=self.require_user_signature,
            user_signature_method=self.user_signature_method,
        )
        if not valid:
            return OperationAuthorizationResult(
                approved=False,
                rejectReason=reason,
                verificationResult=VerificationResult.fail(reason, error_code(reason, "MANDATE")),
            )
        with self._pending_lock:
            self._pending.pop(operation_id, None)
        return OperationAuthorizationResult(
            operationId=operation_id,
            verificationResult=VerificationResult.ok(),
            approved=True,
        )

    def _prune_expired(self) -> None:
        now = int(time.time())
        with self._pending_lock:
            expired = [
                operation_id
                for operation_id, pending in self._pending.items()
                if int(pending.get("expireAtEpoch") or 0) <= now
            ]
            for operation_id in expired:
                self._pending.pop(operation_id, None)


__all__ = ["OperationAuthorizationService"]
