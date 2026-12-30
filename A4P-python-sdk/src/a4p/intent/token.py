"""Intent-token issuance, verification, and scope matching."""

from __future__ import annotations

import calendar
import fnmatch
import secrets
import time
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from a4p.intent.mandate import (
    normalize_intent_mandate,
    verify_intent_mandate,
)
from a4p.intent.scope import (
    normalize_action_specs,
    normalize_execution_policy,
    normalize_intent_scope,
    params_match_intent_scope,
)
from a4p.intent.signing import intent_server_signing_key
from a4p.mandate_security import canonical_json
from a4p.security import ed25519_sign_text, ed25519_verify_text
from a4p.types import IntentToken
from a4p.user_signature import A4PUserSignatureMethod


_TOKEN_SIGN_ALG = "EdDSA"
_TOKEN_KEY_ID = "server#intent-token-v1"


def _intent_token_key_id(mandate_id: str) -> str:
    normalized_mandate_id = mandate_id.strip()
    if not normalized_mandate_id:
        return _TOKEN_KEY_ID
    return f"{_TOKEN_KEY_ID}:{normalized_mandate_id}"


def _intent_token_core_payload(token: Mapping[str, Any]) -> dict[str, Any]:
    payload = {
        "type": token.get("type", ""),
        "tokenId": token.get("tokenId", ""),
        "mandateId": token.get("mandateId", ""),
        "subject": token.get("subject", {}),
        "user": token.get("user", {}),
        "intent": normalize_intent_scope(token.get("intent")),
        "issuedAt": token.get("issuedAt", ""),
        "expireAt": token.get("expireAt", ""),
        "nonce": token.get("nonce", ""),
    }
    parent_token_id = token.get("parentTokenId")
    if isinstance(parent_token_id, str) and parent_token_id.strip():
        payload["parentTokenId"] = parent_token_id
    return payload


def issue_intent_token(
    mandate: Mapping[str, Any],
    *,
    user_id: str,
    verified_mandate: bool = False,
    require_user_signature: bool = True,
    user_signature_method: A4PUserSignatureMethod | None = None,
) -> IntentToken:
    if not verified_mandate:
        valid, err = verify_intent_mandate(
            dict(mandate),
            require_user_signature=require_user_signature,
            user_signature_method=user_signature_method,
        )
        if not valid:
            raise ValueError(f"invalid intent mandate: {err}")

    normalized = normalize_intent_mandate(mandate)
    mandate_id = str(normalized.get("mandateId") or "").strip()
    if not mandate_id:
        raise ValueError("mandateId missing")
    subject = normalized.get("subject") if isinstance(normalized.get("subject"), dict) else {}
    intent = normalized.get("intent") if isinstance(normalized.get("intent"), dict) else {}
    valid_time = normalized.get("validTime") if isinstance(normalized.get("validTime"), dict) else {}

    issued_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    expire_at = str(valid_time.get("end") or "").strip()
    if not expire_at:
        raise ValueError("mandate validTime.end missing")

    token: IntentToken = {
        "type": "a4p/v1/intent-token",
        "tokenId": secrets.token_hex(16),
        "mandateId": mandate_id,
        "subject": {
            "type": str(subject.get("type") or "agent").strip() or "agent",
            "id": str(subject.get("id") or "").strip(),
        },
        "user": {"id": user_id.strip() or "user:unknown"},
        "intent": normalize_intent_scope(intent),
        "issuedAt": issued_at,
        "expireAt": expire_at,
        "nonce": secrets.token_urlsafe(16),
        "signature": "",
        "alg": _TOKEN_SIGN_ALG,
        "keyId": _intent_token_key_id(mandate_id),
    }
    if isinstance(subject.get("agentKey"), dict):
        token["subject"]["agentKey"] = deepcopy(subject["agentKey"])
    token["signature"] = ed25519_sign_text(
        canonical_json({"scope": "server.intent_token", "token": _intent_token_core_payload(token)}),
        intent_server_signing_key(),
    )
    return token


def params_match_intent_token(
    token: dict[str, Any],
    *,
    action: str,
    params: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    intent_raw = token.get("intent")
    intent = intent_raw if isinstance(intent_raw, dict) else {}
    return params_match_intent_scope(intent, action=action, params=params)


def _expire_at_epoch(expire_at: str) -> int:
    return calendar.timegm(time.strptime(expire_at, "%Y-%m-%dT%H:%M:%SZ"))


def _verify_token_core(token: Mapping[str, Any]) -> tuple[bool, str]:
    if token.get("type") != "a4p/v1/intent-token":
        return False, "Invalid token type"
    token_alg = str(token.get("alg") or "").strip()
    if token_alg != _TOKEN_SIGN_ALG:
        return False, f"Token alg mismatch: expected '{_TOKEN_SIGN_ALG}', got '{token_alg}'"
    signature = str(token.get("signature") or "").strip()
    if not signature:
        return False, "Token signature missing"
    mandate_id = str(token.get("mandateId") or "").strip()
    if not mandate_id:
        return False, "Token mandateId missing"
    key_id = str(token.get("keyId") or "").strip()
    expected_key_id = _intent_token_key_id(mandate_id)
    if key_id != expected_key_id:
        return False, f"Token keyId mismatch: expected '{expected_key_id}', got '{key_id}'"
    parent_token_id = token.get("parentTokenId")
    if parent_token_id is not None and (
        not isinstance(parent_token_id, str) or not parent_token_id.strip()
    ):
        return False, "Token parentTokenId invalid"
    try:
        token_payload = canonical_json(
            {"scope": "server.intent_token", "token": _intent_token_core_payload(token)}
        )
    except ValueError as exc:
        return False, str(exc)
    if not ed25519_verify_text(
        token_payload,
        signature,
        intent_server_signing_key().public_key(),
    ):
        return False, "Token signature invalid"
    expire_at = str(token.get("expireAt") or "").strip()
    if not expire_at:
        return False, "Token expireAt missing"
    try:
        expire_ts = _expire_at_epoch(expire_at)
    except ValueError:
        return False, "Token expireAt format invalid"
    if time.time() > expire_ts:
        return False, "Token expired"
    return True, ""


def _has_wildcard(value: str) -> bool:
    return any(ch in value for ch in "*?[")


def _param_value_attenuates(parent_value: Any, child_value: Any) -> bool:
    if parent_value == "*":
        return True
    if isinstance(parent_value, str) and isinstance(child_value, str):
        if child_value == parent_value:
            return True
        if _has_wildcard(parent_value):
            if _has_wildcard(child_value):
                return False
            return fnmatch.fnmatchcase(child_value, parent_value)
        return False
    return child_value == parent_value


def _action_attenuates(parent_action: dict[str, Any], child_action: dict[str, Any]) -> bool:
    if parent_action["name"] != child_action["name"]:
        return False
    if not parent_action["allowExtraParams"] and child_action["allowExtraParams"]:
        return False
    parent_params = parent_action["params"]
    child_params = child_action["params"]
    if parent_params == "*":
        return True
    if child_params == "*" or not isinstance(child_params, dict):
        return False
    if not isinstance(parent_params, dict):
        return False
    for key, parent_value in parent_params.items():
        if key not in child_params:
            return False
        if not _param_value_attenuates(parent_value, child_params[key]):
            return False
    if not parent_action["allowExtraParams"] and set(child_params) - set(parent_params):
        return False
    return True


def _attenuate_actions(
    parent_actions: list[dict[str, Any]],
    child_actions: Any,
) -> list[dict[str, Any]]:
    normalized_child = normalize_action_specs(child_actions)
    for child_action in normalized_child:
        candidates = [
            parent_action
            for parent_action in parent_actions
            if parent_action["name"] == child_action["name"]
        ]
        if not candidates:
            raise ValueError(
                f"Delegated action '{child_action['name']}' is not allowed by parent token"
            )
        if not any(_action_attenuates(parent_action, child_action) for parent_action in candidates):
            raise ValueError(
                f"Delegated action '{child_action['name']}' must not broaden parent params "
                "or allowExtraParams"
            )
    return normalized_child


def derive_intent_token(
    parent_token: Mapping[str, Any],
    *,
    actions: Any | None = None,
    execution_policy: Any | None = None,
    expire_at: str | None = None,
    validity_seconds: int | None = None,
) -> IntentToken:
    """Derive a restricted child intent token from an existing valid parent token."""
    if not isinstance(parent_token, Mapping):
        raise ValueError("parent token must be an object")
    parent = deepcopy(dict(parent_token))
    valid, reason = _verify_token_core(parent)
    if not valid:
        raise ValueError(f"invalid parent token: {reason}")
    parent_token_id = str(parent.get("tokenId") or "").strip()
    if not parent_token_id:
        raise ValueError("parent token tokenId missing")
    parent_intent = normalize_intent_scope(parent.get("intent"))
    parent_actions = parent_intent["actions"]
    child_actions = (
        _attenuate_actions(parent_actions, actions)
        if actions is not None
        else deepcopy(parent_actions)
    )
    parent_policy = parent_intent.get("executionPolicy")
    if execution_policy is not None:
        child_policy = normalize_execution_policy(execution_policy)
        if child_policy is None:
            raise ValueError("delegated executionPolicy must include maxExecutions")
        if parent_policy is not None and child_policy["maxExecutions"] > parent_policy["maxExecutions"]:
            raise ValueError("delegated executionPolicy.maxExecutions exceeds parent token limit")
    else:
        child_policy = deepcopy(parent_policy)
    child_intent: dict[str, Any] = {"actions": child_actions}
    if child_policy is not None:
        child_intent["executionPolicy"] = child_policy

    parent_expire_at = str(parent.get("expireAt") or "").strip()
    try:
        parent_expire_epoch = _expire_at_epoch(parent_expire_at)
    except ValueError as exc:
        raise ValueError("invalid parent token expireAt") from exc
    if expire_at is not None and validity_seconds is not None:
        raise ValueError("specify only one of expire_at or validity_seconds")
    if expire_at is not None:
        child_expire_at = str(expire_at).strip()
        try:
            child_expire_epoch = _expire_at_epoch(child_expire_at)
        except ValueError as exc:
            raise ValueError("delegated token expireAt format invalid") from exc
    elif validity_seconds is not None:
        if isinstance(validity_seconds, bool) or not isinstance(validity_seconds, int) or validity_seconds <= 0:
            raise ValueError("validity_seconds must be a positive integer")
        child_expire_epoch = int(time.time()) + validity_seconds
        if child_expire_epoch > parent_expire_epoch:
            raise ValueError("delegated token expireAt must not exceed parent token expiry")
        try:
            child_expire_at = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(child_expire_epoch)
            )
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("delegated token validitySeconds out of range") from exc
    else:
        child_expire_at = parent_expire_at
        child_expire_epoch = parent_expire_epoch
    if child_expire_epoch > parent_expire_epoch:
        raise ValueError("delegated token expireAt must not exceed parent token expiry")

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    mandate_id = str(parent.get("mandateId") or "").strip()
    child: IntentToken = {
        "type": "a4p/v1/intent-token",
        "tokenId": secrets.token_hex(16),
        "mandateId": mandate_id,
        "parentTokenId": parent_token_id,
        "subject": deepcopy(parent.get("subject") if isinstance(parent.get("subject"), dict) else {}),
        "user": deepcopy(parent.get("user") if isinstance(parent.get("user"), dict) else {}),
        "intent": normalize_intent_scope(child_intent),
        "issuedAt": now_iso,
        "expireAt": child_expire_at,
        "nonce": secrets.token_urlsafe(16),
        "signature": "",
        "alg": _TOKEN_SIGN_ALG,
        "keyId": _intent_token_key_id(mandate_id),
    }
    child["signature"] = ed25519_sign_text(
        canonical_json({"scope": "server.intent_token", "token": _intent_token_core_payload(child)}),
        intent_server_signing_key(),
    )
    return child


def verify_intent_token(
    token: dict[str, Any],
    *,
    action: str,
    params: dict[str, Any] | None = None,
    expected_agent_id: str | None = None,
    expected_user_id: str | None = None,
    expected_agent_key_id: str | None = None,
    expected_parent_token_id: str | None = None,
) -> tuple[bool, str]:
    valid, reason = _verify_token_core(token)
    if not valid:
        return False, reason
    subject = token.get("subject") if isinstance(token.get("subject"), dict) else {}
    user = token.get("user") if isinstance(token.get("user"), dict) else {}
    if expected_agent_id:
        actual_agent_id = str(subject.get("id") or "").strip()
        if actual_agent_id != expected_agent_id:
            return False, f"Token subject mismatch: expected '{expected_agent_id}', got '{actual_agent_id}'"
    if expected_agent_key_id:
        agent_key = subject.get("agentKey") if isinstance(subject.get("agentKey"), dict) else {}
        actual_key_id = str(agent_key.get("kid") or agent_key.get("keyId") or "").strip()
        if actual_key_id != expected_agent_key_id:
            return False, f"Token agent key mismatch: expected '{expected_agent_key_id}', got '{actual_key_id}'"
    if expected_user_id:
        actual_user_id = str(user.get("id") or "").strip()
        if actual_user_id != expected_user_id:
            return False, f"Token user mismatch: expected '{expected_user_id}', got '{actual_user_id}'"
    if expected_parent_token_id is not None:
        expected_parent = expected_parent_token_id.strip()
        actual_parent_token_id = str(token.get("parentTokenId") or "").strip()
        if not expected_parent or actual_parent_token_id != expected_parent:
            return False, (
                f"Token parent mismatch: expected '{expected_parent_token_id}', "
                f"got '{actual_parent_token_id}'"
            )
    return params_match_intent_token(token, action=action, params=params)


__all__ = [
    "derive_intent_token",
    "issue_intent_token",
    "params_match_intent_token",
    "verify_intent_token",
]
