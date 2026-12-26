from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from a4p.intent.usage_store import (
    IntentTokenRevocationStoreError,
    SQLiteIntentTokenUsageStore,
)


def test_sqlite_store_revokes_token_idempotently_and_persists(tmp_path) -> None:
    path = tmp_path / "usage.sqlite3"
    store = SQLiteIntentTokenUsageStore(path)

    first = store.revoke_token("tok-1", mandate_id="mandate-1", reason="compromised")
    assert first["tokenId"] == "tok-1"
    assert first["mandateId"] == "mandate-1"
    assert first["reason"] == "compromised"
    assert first["alreadyRevoked"] is False

    second = store.revoke_token("tok-1", mandate_id="other", reason="ignored")
    assert second["alreadyRevoked"] is True
    assert second["mandateId"] == "mandate-1"
    assert second["reason"] == "compromised"
    assert second["revokedAt"] == first["revokedAt"]

    reopened = SQLiteIntentTokenUsageStore(path)
    assert reopened.is_revoked(token_id="tok-1") is True
    status = reopened.get_revocation(token_id="tok-1")
    assert status is not None and status["scope"] == "token"
    assert status["reason"] == "compromised"


def test_sqlite_store_revokes_mandate_and_blocks_consume(tmp_path) -> None:
    store = SQLiteIntentTokenUsageStore(tmp_path / "usage.sqlite3")
    assert store.is_revoked(token_id="tok-x", mandate_id="mandate-x") is False

    revoked = store.revoke_mandate("mandate-x", reason="user revoked intent")
    assert revoked["mandateId"] == "mandate-x"
    assert revoked["alreadyRevoked"] is False
    assert store.is_revoked(token_id="any-token", mandate_id="mandate-x") is True

    # token-level revocation is enforced inside the same consumption transaction
    store.revoke_token("tok-blocked", reason="stop")
    consumed, used = store.consume(token_id="tok-blocked", max_executions=3, expire_at_epoch=10**12)
    assert consumed is False
    assert used == -1


def test_sqlite_store_revocation_validation_and_errors(tmp_path) -> None:
    store = SQLiteIntentTokenUsageStore(tmp_path / "usage.sqlite3")
    with pytest.raises(ValueError):
        store.revoke_token("")
    with pytest.raises(ValueError):
        store.revoke_mandate("   ")

    bad_path = tmp_path / "file-instead-of-dir"
    bad_path.write_text("not a directory", encoding="utf-8")
    bad_store = SQLiteIntentTokenUsageStore(bad_path / "usage.sqlite3")
    with pytest.raises(IntentTokenRevocationStoreError):
        bad_store.is_revoked(token_id="tok-1")
    with pytest.raises(IntentTokenRevocationStoreError):
        bad_store.revoke_token("tok-1")


def test_sqlite_store_concurrent_revoke_token(tmp_path) -> None:
    path = tmp_path / "usage.sqlite3"
    stores = [SQLiteIntentTokenUsageStore(path) for _ in range(4)]

    def revoke(i: int):
        return stores[i % len(stores)].revoke_token("tok-race", reason=f"r{i}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(revoke, range(8)))

    assert len(results) == 8
    assert sum(1 for item in results if item["alreadyRevoked"] is False) == 1
    assert all(item["revokedAt"] == results[0]["revokedAt"] for item in results)


def test_token_only_revocation_query_uses_persisted_mandate_mapping(tmp_path) -> None:
    store = SQLiteIntentTokenUsageStore(tmp_path / "usage.sqlite3")
    store.register_token_mandate("tok-child", "mandate-parent")
    store.revoke_mandate("mandate-parent", reason="parent withdrawn")

    assert store.is_revoked(token_id="tok-child") is True
    status = store.get_revocation(token_id="tok-child")
    assert status is not None
    assert status["scope"] == "mandate"
    assert status["mandateId"] == "mandate-parent"


def test_consume_checks_mandate_revocation_in_same_transaction(tmp_path) -> None:
    store = SQLiteIntentTokenUsageStore(tmp_path / "usage.sqlite3")
    store.revoke_mandate("mandate-race", reason="withdrawn")
    consumed, used = store.consume(
        token_id="tok-race",
        max_executions=2,
        expire_at_epoch=10**12,
        mandate_id="mandate-race",
    )
    assert (consumed, used) == (False, -1)


def test_sqlite_store_refund_consumption_restores_quota(tmp_path) -> None:
    store = SQLiteIntentTokenUsageStore(tmp_path / "usage.sqlite3")
    expire_at = 10**12
    assert store.consume(token_id="tok-refund", max_executions=1, expire_at_epoch=expire_at) == (True, 1)
    assert store.refund_consumption(
        token_id="tok-refund", max_executions=1, expire_at_epoch=expire_at
    ) is True
    assert store.consume(token_id="tok-refund", max_executions=1, expire_at_epoch=expire_at) == (True, 1)
    assert store.refund_consumption(
        token_id="tok-missing", max_executions=1, expire_at_epoch=expire_at
    ) is False
