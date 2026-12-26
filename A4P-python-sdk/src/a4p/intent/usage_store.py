"""Persistent execution-usage storage for A4P intent tokens."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Protocol


DEFAULT_INTENT_TOKEN_USAGE_DB_PATH = ".a4p/intent_token_usage.sqlite3"


class IntentTokenUsageStoreError(RuntimeError):
    """Raised when token usage cannot be consumed safely."""


class IntentTokenRevocationStoreError(RuntimeError):
    """Raised when token revocation state cannot be read or updated safely."""


class A4PIntentTokenUsageStore(Protocol):
    def consume(
        self,
        *,
        token_id: str,
        max_executions: int,
        expire_at_epoch: int,
    ) -> tuple[bool, int]:
        """Atomically consume one execution and return (consumed, executions_used)."""


def default_intent_token_usage_db_path() -> str:
    """Return the configured SQLite path for intent-token usage state."""
    return (os.getenv("A4P_USAGE_DB_PATH") or DEFAULT_INTENT_TOKEN_USAGE_DB_PATH).strip()


class SQLiteIntentTokenUsageStore:
    """SQLite-backed token usage store with atomic cross-process consumption."""

    def __init__(self, path: str | Path | None = None, *, timeout_seconds: float = 5.0) -> None:
        configured_path = str(path) if path is not None else default_intent_token_usage_db_path()
        if not configured_path.strip():
            raise ValueError("Intent token usage database path must not be empty")
        if timeout_seconds <= 0:
            raise ValueError("Intent token usage database timeout must be positive")
        self.path = Path(configured_path.strip())
        self.timeout_seconds = float(timeout_seconds)

    _SCHEMA_SQL = """
        CREATE TABLE IF NOT EXISTS intent_token_usage (
            token_id TEXT PRIMARY KEY,
            executions_used INTEGER NOT NULL,
            executions_limit INTEGER NOT NULL,
            expire_at_epoch INTEGER NOT NULL
        )
    """

    _REVOCATION_SCHEMA_SQL = (
        """
        CREATE TABLE IF NOT EXISTS intent_token_revocations (
            token_id TEXT PRIMARY KEY,
            mandate_id TEXT NOT NULL DEFAULT '',
            revoked_at INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT ''
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS intent_mandate_revocations (
            mandate_id TEXT PRIMARY KEY,
            revoked_at INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT ''
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS intent_token_mandates (
            token_id TEXT PRIMARY KEY,
            mandate_id TEXT NOT NULL
        )
        """,
    )

    # Creating the database file concurrently makes SQLite hand a read-only handle
    # to one of the connections; a single short retry is enough to recover.
    _WRITE_RETRY_ATTEMPTS = 2

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=self.timeout_seconds,
            isolation_level=None,
        )
        connection.execute(f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}")
        connection.execute(self._SCHEMA_SQL)
        for statement in self._REVOCATION_SCHEMA_SQL:
            connection.execute(statement)
        return connection

    def _run_readonly_retry(self, operation):
        for attempt in range(self._WRITE_RETRY_ATTEMPTS):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                is_last_attempt = attempt + 1 >= self._WRITE_RETRY_ATTEMPTS
                if is_last_attempt or "readonly" not in str(exc).lower():
                    raise IntentTokenRevocationStoreError(
                        "Intent token revocation store unavailable"
                    ) from exc
                time.sleep(0.01)
            except (OSError, sqlite3.Error) as exc:
                raise IntentTokenRevocationStoreError(
                    "Intent token revocation store unavailable"
                ) from exc
        raise IntentTokenRevocationStoreError("Intent token revocation store unavailable")

    def revoke_token(
        self,
        token_id: str,
        *,
        mandate_id: str | None = None,
        reason: str = "",
    ) -> dict[str, object]:
        normalized_token_id = str(token_id or "").strip()
        if not normalized_token_id:
            raise ValueError("token_id must not be empty")
        normalized_mandate_id = str(mandate_id or "").strip()
        normalized_reason = str(reason or "").strip()

        def _revoke() -> dict[str, object]:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    """
                    SELECT mandate_id, revoked_at, reason
                    FROM intent_token_revocations WHERE token_id = ?
                    """,
                    (normalized_token_id,),
                ).fetchone()
                already_revoked = existing is not None
                if existing is None:
                    revoked_at = int(time.time())
                    connection.execute(
                        """
                        INSERT INTO intent_token_revocations
                            (token_id, mandate_id, revoked_at, reason)
                        VALUES (?, ?, ?, ?)
                        """,
                        (normalized_token_id, normalized_mandate_id, revoked_at, normalized_reason),
                    )
                    record_mandate_id = normalized_mandate_id
                    record_reason = normalized_reason
                else:
                    record_mandate_id = str(existing[0] or "")
                    revoked_at = int(existing[1])
                    record_reason = str(existing[2] or "")
                connection.commit()
                return {
                    "tokenId": normalized_token_id,
                    "mandateId": record_mandate_id,
                    "revokedAt": revoked_at,
                    "reason": record_reason,
                    "alreadyRevoked": already_revoked,
                }
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.close()

        return self._run_readonly_retry(_revoke)

    def revoke_mandate(self, mandate_id: str, *, reason: str = "") -> dict[str, object]:
        normalized_mandate_id = str(mandate_id or "").strip()
        if not normalized_mandate_id:
            raise ValueError("mandate_id must not be empty")
        normalized_reason = str(reason or "").strip()

        def _revoke() -> dict[str, object]:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT revoked_at, reason FROM intent_mandate_revocations WHERE mandate_id = ?",
                    (normalized_mandate_id,),
                ).fetchone()
                already_revoked = existing is not None
                if existing is None:
                    revoked_at = int(time.time())
                    connection.execute(
                        """
                        INSERT INTO intent_mandate_revocations (mandate_id, revoked_at, reason)
                        VALUES (?, ?, ?)
                        """,
                        (normalized_mandate_id, revoked_at, normalized_reason),
                    )
                    record_reason = normalized_reason
                else:
                    revoked_at = int(existing[0])
                    record_reason = str(existing[1] or "")
                connection.commit()
                return {
                    "mandateId": normalized_mandate_id,
                    "revokedAt": revoked_at,
                    "reason": record_reason,
                    "alreadyRevoked": already_revoked,
                }
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.close()

        return self._run_readonly_retry(_revoke)

    def register_token_mandate(self, token_id: str, mandate_id: str) -> dict[str, object]:
        """Persist the token→mandate relation so token-only revocation queries work."""
        normalized_token_id = str(token_id or "").strip()
        normalized_mandate_id = str(mandate_id or "").strip()
        if not normalized_token_id:
            raise ValueError("token_id must not be empty")
        if not normalized_mandate_id:
            raise ValueError("mandate_id must not be empty")

        def _register() -> dict[str, object]:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT mandate_id FROM intent_token_mandates WHERE token_id = ?",
                    (normalized_token_id,),
                ).fetchone()
                if existing is not None and str(existing[0] or "") != normalized_mandate_id:
                    raise ValueError("token_id is already bound to another mandate")
                if existing is None:
                    connection.execute(
                        "INSERT INTO intent_token_mandates (token_id, mandate_id) VALUES (?, ?)",
                        (normalized_token_id, normalized_mandate_id),
                    )
                connection.commit()
                return {"tokenId": normalized_token_id, "mandateId": normalized_mandate_id}
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.close()

        return self._run_readonly_retry(_register)

    def refund_consumption(
        self,
        *,
        token_id: str,
        max_executions: int,
        expire_at_epoch: int,
    ) -> bool:
        """Undo one consumed execution when a post-consumption audit write fails."""
        normalized_token_id = str(token_id or "").strip()
        if not normalized_token_id:
            raise ValueError("token_id must not be empty")
        if isinstance(max_executions, bool) or not isinstance(max_executions, int) or max_executions <= 0:
            raise ValueError("max_executions must be a positive integer")
        if isinstance(expire_at_epoch, bool) or not isinstance(expire_at_epoch, int) or expire_at_epoch <= 0:
            raise ValueError("expire_at_epoch must be a positive integer")

        def _refund() -> bool:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """
                    SELECT executions_used, executions_limit, expire_at_epoch
                    FROM intent_token_usage WHERE token_id = ?
                    """,
                    (normalized_token_id,),
                ).fetchone()
                if row is None:
                    connection.commit()
                    return False
                used, stored_limit, stored_expire = (int(value) for value in row)
                if stored_limit != max_executions or stored_expire != expire_at_epoch:
                    raise IntentTokenUsageStoreError(
                        "Stored intent token usage policy does not match the signed token"
                    )
                if used <= 1:
                    connection.execute(
                        "DELETE FROM intent_token_usage WHERE token_id = ?",
                        (normalized_token_id,),
                    )
                else:
                    connection.execute(
                        "UPDATE intent_token_usage SET executions_used = ? WHERE token_id = ?",
                        (used - 1, normalized_token_id),
                    )
                connection.commit()
                return True
            except IntentTokenUsageStoreError:
                if connection.in_transaction:
                    connection.rollback()
                raise
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.close()

        return self._run_readonly_retry(_refund)

    def get_revocation(
        self,
        *,
        token_id: str | None = None,
        mandate_id: str | None = None,
    ) -> dict[str, object] | None:
        normalized_token_id = str(token_id or "").strip()
        normalized_mandate_id = str(mandate_id or "").strip()

        def _get() -> dict[str, object] | None:
            connection = self._connect()
            try:
                if normalized_token_id:
                    row = connection.execute(
                        """
                        SELECT mandate_id, revoked_at, reason
                        FROM intent_token_revocations WHERE token_id = ?
                        """,
                        (normalized_token_id,),
                    ).fetchone()
                    if row is not None:
                        return {
                            "scope": "token",
                            "tokenId": normalized_token_id,
                            "mandateId": str(row[0] or ""),
                            "revokedAt": int(row[1]),
                            "reason": str(row[2] or ""),
                        }
                effective_mandate_id = normalized_mandate_id
                if not effective_mandate_id and normalized_token_id:
                    row = connection.execute(
                        "SELECT mandate_id FROM intent_token_mandates WHERE token_id = ?",
                        (normalized_token_id,),
                    ).fetchone()
                    if row is not None:
                        effective_mandate_id = str(row[0] or "")
                if effective_mandate_id:
                    row = connection.execute(
                        "SELECT revoked_at, reason FROM intent_mandate_revocations WHERE mandate_id = ?",
                        (effective_mandate_id,),
                    ).fetchone()
                    if row is not None:
                        return {
                            "scope": "mandate",
                            "mandateId": effective_mandate_id,
                            "revokedAt": int(row[0]),
                            "reason": str(row[1] or ""),
                        }
                return None
            finally:
                connection.close()

        return self._run_readonly_retry(_get)

    def is_revoked(
        self,
        *,
        token_id: str | None = None,
        mandate_id: str | None = None,
    ) -> bool:
        return self.get_revocation(token_id=token_id, mandate_id=mandate_id) is not None

    def consume(
        self,
        *,
        token_id: str,
        max_executions: int,
        expire_at_epoch: int,
        mandate_id: str | None = None,
    ) -> tuple[bool, int]:
        normalized_token_id = token_id.strip()
        if not normalized_token_id:
            raise ValueError("token_id must not be empty")
        if isinstance(max_executions, bool) or not isinstance(max_executions, int) or max_executions <= 0:
            raise ValueError("max_executions must be a positive integer")
        if isinstance(expire_at_epoch, bool) or not isinstance(expire_at_epoch, int) or expire_at_epoch <= 0:
            raise ValueError("expire_at_epoch must be a positive integer")
        normalized_mandate_id = str(mandate_id or "").strip()

        for attempt in range(self._WRITE_RETRY_ATTEMPTS):
            try:
                return self._consume_once(
                    normalized_token_id=normalized_token_id,
                    max_executions=max_executions,
                    expire_at_epoch=expire_at_epoch,
                    normalized_mandate_id=normalized_mandate_id,
                )
            except sqlite3.OperationalError as exc:
                is_last_attempt = attempt + 1 >= self._WRITE_RETRY_ATTEMPTS
                if is_last_attempt or "readonly" not in str(exc).lower():
                    raise IntentTokenUsageStoreError("Intent token usage store unavailable") from exc
                time.sleep(0.01)
            except (OSError, sqlite3.Error) as exc:
                raise IntentTokenUsageStoreError("Intent token usage store unavailable") from exc

        # Unreachable: the loop either returns or raises.
        raise IntentTokenUsageStoreError("Intent token usage store unavailable")

    def _consume_once(
        self,
        *,
        normalized_token_id: str,
        max_executions: int,
        expire_at_epoch: int,
        normalized_mandate_id: str = "",
    ) -> tuple[bool, int]:
        connection: sqlite3.Connection | None = None
        try:
            # Make sure the schema exists *before* opening the write transaction.
            # Previously "BEGIN IMMEDIATE" ran first, so when two connections raced
            # to create a brand-new database file one of them ended up with
            # "attempt to write a readonly database".
            connection = self._connect()
            connection.execute("BEGIN IMMEDIATE")
            revoked = connection.execute(
                "SELECT 1 FROM intent_token_revocations WHERE token_id = ?",
                (normalized_token_id,),
            ).fetchone()
            if revoked is None and normalized_mandate_id:
                revoked = connection.execute(
                    "SELECT 1 FROM intent_mandate_revocations WHERE mandate_id = ?",
                    (normalized_mandate_id,),
                ).fetchone()
            if revoked is not None:
                connection.commit()
                return False, -1
            now_epoch = int(time.time())
            if now_epoch >= expire_at_epoch:
                # An already-expired token must never be consumable. The sweep below
                # deletes expired rows and the "row is None" branch then re-inserts the
                # token with executions_used = 1, so without this guard an expired token
                # would report success forever and its quota would never advance.
                connection.execute(
                    "DELETE FROM intent_token_usage WHERE token_id = ?",
                    (normalized_token_id,),
                )
                connection.commit()
                return False, 0
            connection.execute(
                "DELETE FROM intent_token_usage WHERE expire_at_epoch <= ?",
                (now_epoch,),
            )
            row = connection.execute(
                """
                SELECT executions_used, executions_limit, expire_at_epoch
                FROM intent_token_usage
                WHERE token_id = ?
                """,
                (normalized_token_id,),
            ).fetchone()

            if row is None:
                executions_used = 1
                connection.execute(
                    """
                    INSERT INTO intent_token_usage (
                        token_id,
                        executions_used,
                        executions_limit,
                        expire_at_epoch
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        normalized_token_id,
                        executions_used,
                        max_executions,
                        expire_at_epoch,
                    ),
                )
                connection.commit()
                return True, executions_used

            executions_used, stored_limit, stored_expire_at = (int(value) for value in row)
            if stored_limit != max_executions or stored_expire_at != expire_at_epoch:
                raise IntentTokenUsageStoreError(
                    "Stored intent token usage policy does not match the signed token"
                )
            if executions_used >= max_executions:
                connection.commit()
                return False, executions_used

            executions_used += 1
            connection.execute(
                "UPDATE intent_token_usage SET executions_used = ? WHERE token_id = ?",
                (executions_used, normalized_token_id),
            )
            connection.commit()
            return True, executions_used
        except IntentTokenUsageStoreError:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        except (OSError, sqlite3.Error):
            if connection is not None and connection.in_transaction:
                connection.rollback()
            # Bubble up so consume() can decide whether a readonly failure is
            # retryable and wrap the rest as "store unavailable".
            raise
        finally:
            if connection is not None:
                connection.close()


__all__ = [
    "A4PIntentTokenUsageStore",
    "DEFAULT_INTENT_TOKEN_USAGE_DB_PATH",
    "IntentTokenRevocationStoreError",
    "IntentTokenUsageStoreError",
    "SQLiteIntentTokenUsageStore",
    "default_intent_token_usage_db_path",
]
