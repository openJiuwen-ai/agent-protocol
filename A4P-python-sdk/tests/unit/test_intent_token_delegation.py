from __future__ import annotations

import time
from typing import Any

import pytest

from a4p import A4PServer, derive_intent_token
from a4p.intent import token as intent_token
from a4p.intent.mandate import create_intent_mandate


def _parent_token(*, actions: list[dict[str, Any]] | None = None, execution_policy: dict[str, Any] | None = None) -> dict[str, Any]:
    mandate = create_intent_mandate(
        server="local://delegation-test",
        agent_id="agent-1",
        agent_public_key={
            "kty": "OKP",
            "kid": "agent-key-1",
            "crv": "Ed25519",
            "x": "test-public-key",
        },
        actions=actions or [{"name": "delete_note", "params": {"note_id": "*", "folder": "docs"}}],
        execution_policy=execution_policy or {"maxExecutions": 5},
        validity_seconds=3600,
        user_signature_method="ed25519",
    )
    return intent_token.issue_intent_token(
        mandate,
        user_id="user-1",
        verified_mandate=True,
    )


def test_derive_restricted_token_verifies_and_binds_parent() -> None:
    parent = _parent_token()
    child = derive_intent_token(
        parent,
        actions=[{"name": "delete_note", "params": {"note_id": "note-1", "folder": "docs"}}],
        execution_policy={"maxExecutions": 2},
        validity_seconds=60,
    )

    assert child["parentTokenId"] == parent["tokenId"]
    assert child["tokenId"] != parent["tokenId"]
    assert child["intent"]["executionPolicy"]["maxExecutions"] == 2
    assert child["expireAt"] <= parent["expireAt"]

    valid, reason = intent_token.verify_intent_token(
        child,
        action="delete_note",
        params={"note_id": "note-1", "folder": "docs"},
        expected_parent_token_id=parent["tokenId"],
    )
    assert valid, reason

    valid, reason = intent_token.verify_intent_token(
        child,
        action="delete_note",
        params={"note_id": "note-1", "folder": "docs"},
        expected_parent_token_id="other-parent",
    )
    assert valid is False
    assert reason.startswith("Token parent mismatch")


def test_derive_rejects_action_not_allowed_by_parent() -> None:
    parent = _parent_token()
    with pytest.raises(ValueError, match="not allowed by parent token"):
        derive_intent_token(
            parent,
            actions=[{"name": "transfer_money", "params": {"amount": "*"}}],
        )


@pytest.mark.parametrize(
    "child_actions",
    [
        [{"name": "delete_note", "params": {"note_id": "*"}}],
        [{"name": "delete_note", "params": "*"}],
        [{"name": "delete_note", "params": {"note_id": "note-*", "folder": "docs"}}],
        [{"name": "delete_note", "params": {"note_id": "*", "folder": "docs"}, "allowExtraParams": True}],
        [{"name": "delete_note", "params": {"note_id": "*", "folder": "docs", "extra": "*"}}],
    ],
)
def test_derive_rejects_broadened_action_scope(child_actions: list[dict[str, Any]]) -> None:
    parent = _parent_token(actions=[{"name": "delete_note", "params": {"note_id": "note-1", "folder": "docs"}}])
    with pytest.raises(ValueError, match="must not broaden"):
        derive_intent_token(parent, actions=child_actions)


def test_derive_allows_narrowing_wildcard_parent_value() -> None:
    parent = _parent_token(actions=[{"name": "delete_note", "params": {"note_id": "note-*"}}])
    child = derive_intent_token(
        parent,
        actions=[{"name": "delete_note", "params": {"note_id": "note-1"}}],
    )
    valid, reason = intent_token.verify_intent_token(
        child,
        action="delete_note",
        params={"note_id": "note-1"},
    )
    assert valid, reason


def test_derive_rejects_more_executions_than_parent() -> None:
    parent = _parent_token(execution_policy={"maxExecutions": 3})
    with pytest.raises(ValueError, match="maxExecutions exceeds parent"):
        derive_intent_token(parent, execution_policy={"maxExecutions": 4})


def test_derive_can_add_execution_limit_when_parent_has_none() -> None:
    mandate = create_intent_mandate(
        server="local://delegation-test",
        agent_id="agent-1",
        actions=[{"name": "delete_note", "params": {"note_id": "*"}}],
        validity_seconds=3600,
        require_user_signature=False,
    )
    parent = intent_token.issue_intent_token(
        mandate,
        user_id="user-1",
        verified_mandate=True,
        require_user_signature=False,
    )
    child = derive_intent_token(parent, execution_policy={"maxExecutions": 1})
    assert child["intent"]["executionPolicy"]["maxExecutions"] == 1


def test_derive_rejects_expiry_after_parent() -> None:
    parent = _parent_token()
    later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))
    with pytest.raises(ValueError, match="must not exceed parent token expiry"):
        derive_intent_token(parent, expire_at=later)
    with pytest.raises(ValueError, match="must not exceed parent token expiry"):
        derive_intent_token(parent, validity_seconds=7200)
    with pytest.raises(ValueError, match="specify only one"):
        derive_intent_token(parent, expire_at=later, validity_seconds=60)
    with pytest.raises(ValueError, match="must not exceed parent token expiry"):
        derive_intent_token(parent, validity_seconds=10**30)


def test_derive_rejects_tampered_or_expired_parent() -> None:
    parent = _parent_token()
    tampered = {**parent, "intent": {**parent["intent"], "actions": [{"name": "delete_note", "params": "*", "allowExtraParams": False}]}}
    with pytest.raises(ValueError, match="invalid parent token"):
        derive_intent_token(tampered)

    expired = {**parent, "expireAt": "2000-01-01T00:00:00Z"}
    with pytest.raises(ValueError, match="invalid parent token"):
        derive_intent_token(expired)


def test_server_derive_entrypoint_returns_child_token() -> None:
    parent = _parent_token()
    server = A4PServer(require_user_signature=False)
    child = server.derive_intent_token(
        {
            "parentToken": parent,
            "actions": [{"name": "delete_note", "params": {"note_id": "note-2", "folder": "docs"}}],
            "executionPolicy": {"maxExecutions": 1},
            "validitySeconds": 30,
        }
    )
    assert child["parentTokenId"] == parent["tokenId"]
    valid, reason = intent_token.verify_intent_token(
        child,
        action="delete_note",
        params={"note_id": "note-2", "folder": "docs"},
    )
    assert valid, reason


def test_verify_rejects_blank_expected_parent_token_id() -> None:
    parent = _parent_token()
    valid, reason = intent_token.verify_intent_token(
        parent,
        action="delete_note",
        params={"note_id": "note-1", "folder": "docs"},
        expected_parent_token_id="",
    )
    assert valid is False
    assert reason.startswith("Token parent mismatch")


def test_derive_rejects_expired_parent_signature_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _parent_token()
    expired = {**parent, "expireAt": "2000-01-01T00:00:00Z"}
    monkeypatch.setattr("a4p.intent.token.ed25519_verify_text", lambda *args: True)
    with pytest.raises(ValueError, match="Token expired"):
        derive_intent_token(expired)
