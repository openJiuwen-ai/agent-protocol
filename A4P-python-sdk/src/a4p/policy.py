"""Dynamic policy hooks for A4P authorization decisions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from a4p.types import JsonDict


@dataclass(frozen=True)
class PolicyDecision:
    """Result returned by a policy evaluator."""

    allowed: bool
    reason: str | None = None
    code: str | None = None
    require_confirmation: bool = False


@dataclass(frozen=True)
class PolicyEvaluationContext:
    """Context passed to a policy evaluator before prepare/complete commits."""

    stage: Literal["prepare", "complete"]
    authorization_type: Literal["intent", "operation"]
    agent_id: str
    user_id: str
    action: str = ""
    params: JsonDict = field(default_factory=dict)
    actions: list[JsonDict] = field(default_factory=list)
    operation: JsonDict = field(default_factory=dict)
    intent: JsonDict = field(default_factory=dict)
    request: JsonDict = field(default_factory=dict)


PolicyEvaluator = Callable[
    [PolicyEvaluationContext],
    PolicyDecision | bool | Mapping[str, Any],
]


def _decision_from_mapping(result: Mapping[str, Any]) -> PolicyDecision:
    allowed = result.get("allowed")
    if not isinstance(allowed, bool):
        raise ValueError("policy decision allowed must be a boolean")
    reason = result.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("policy decision reason must be a string")
    code = result.get("code")
    if code is not None and not isinstance(code, str):
        raise ValueError("policy decision code must be a string")
    require_confirmation = result.get(
        "requireConfirmation", result.get("require_confirmation", False)
    )
    if not isinstance(require_confirmation, bool):
        raise ValueError("policy decision requireConfirmation must be a boolean")
    return PolicyDecision(
        allowed=allowed,
        reason=reason,
        code=code,
        require_confirmation=require_confirmation,
    )


def normalize_policy_decision(
    result: PolicyDecision | bool | Mapping[str, Any],
) -> PolicyDecision:
    if isinstance(result, PolicyDecision):
        return result
    if isinstance(result, bool):
        return PolicyDecision(allowed=result)
    if isinstance(result, Mapping):
        return _decision_from_mapping(result)
    raise TypeError("policy evaluator must return bool, PolicyDecision, or mapping")


def evaluate_policy(
    evaluator: PolicyEvaluator | None,
    context: PolicyEvaluationContext,
) -> PolicyDecision:
    """Run a policy evaluator, defaulting to allow/fail-closed semantics."""
    if evaluator is None:
        return PolicyDecision(allowed=True)
    try:
        decision = normalize_policy_decision(evaluator(context))
    except Exception:  # noqa: BLE001 - evaluator failure must never grant access
        return PolicyDecision(
            allowed=False,
            reason="Policy evaluation failed",
            code="POLICY_EVALUATOR_ERROR",
        )
    if decision.allowed:
        return decision
    if decision.require_confirmation:
        return PolicyDecision(
            allowed=False,
            reason=decision.reason or "Policy requires additional confirmation",
            code=decision.code or "POLICY_CONFIRMATION_REQUIRED",
            require_confirmation=True,
        )
    return PolicyDecision(
        allowed=False,
        reason=decision.reason or "Policy denied authorization",
        code=decision.code or "POLICY_DENIED",
    )


def decision_code(decision: PolicyDecision) -> str:
    return decision.code or ("POLICY_DENIED")


__all__ = [
    "PolicyDecision",
    "PolicyEvaluationContext",
    "PolicyEvaluator",
    "decision_code",
    "evaluate_policy",
    "normalize_policy_decision",
]
