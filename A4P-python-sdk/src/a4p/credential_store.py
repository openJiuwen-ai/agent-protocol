"""Carrier-neutral user credential storage."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from tempfile import NamedTemporaryFile
from collections.abc import Callable, Iterator
from typing import Any, Protocol, TypeVar


CREDENTIAL_STORE_SCHEMA_VERSION = 2
_logger = logging.getLogger(__name__)

# Credentials live in one JSON file that every process rewrites wholesale, so a
# per-instance threading.Lock is not enough: two processes (for example the
# server and a separately started user authorizer) read the same snapshot and
# the slower one silently replaces the other's record. Every read-modify-write
# cycle is therefore serialized by an OS-level lock on a sidecar file.
LOCK_RETRY_INTERVAL_SECONDS = 0.01
LOCK_TIMEOUT_SECONDS = 10.0
REPLACE_RETRY_ATTEMPTS = 5
# Only contention errors mean "another process holds the lock". Anything else
# (bad handle, closed file, permission on the sidecar path) must surface as a
# real error instead of a misleading lock timeout.
_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})
_LOCK_CONTENTION_WINERRORS = frozenset({33, 36})  # ERROR_LOCK_VIOLATION, ERROR_SHARING_BUFFER_EXCEEDED


def _is_lock_contention(exc: OSError) -> bool:
    """Return whether *exc* reports a busy lock rather than a broken handle."""
    if getattr(exc, "winerror", None) in _LOCK_CONTENTION_WINERRORS:
        return True
    return exc.errno in _LOCK_CONTENTION_ERRNOS


class CredentialStoreFormatError(ValueError):
    """Raised when a persisted credential file has an invalid or unsupported format."""


class CredentialStoreLockError(RuntimeError):
    """Raised when the cross-process credential store lock cannot be acquired."""


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive inter-process lock for one credential store file.

    Acquisition is always non-blocking plus bounded retries, so both platforms
    fail with ``CredentialStoreLockError`` after ``LOCK_TIMEOUT_SECONDS``
    instead of one platform blocking forever and the other timing out.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            def _try_lock() -> None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def _try_lock() -> None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while True:
            try:
                _try_lock()
                break
            except OSError as exc:
                if not _is_lock_contention(exc):
                    raise
                if time.monotonic() >= deadline:
                    raise CredentialStoreLockError(
                        f"Timed out waiting for credential store lock {lock_path}"
                    ) from None
                time.sleep(LOCK_RETRY_INTERVAL_SECONDS)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()



@dataclass(frozen=True)
class UserCredentialRecord:
    userId: str
    credentialId: str
    signatureMethod: str
    publicKey: dict[str, Any]
    details: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    createdAt: str = ""


_CREDENTIAL_RECORD_FIELDS = {item.name for item in fields(UserCredentialRecord)}


def _valid_record(record: UserCredentialRecord) -> bool:
    return (
        all(
            isinstance(value, str) and value.strip()
            for value in (record.userId, record.credentialId, record.signatureMethod)
        )
        and isinstance(record.publicKey, dict)
        and isinstance(record.details, dict)
        and isinstance(record.metadata, dict)
        and isinstance(record.createdAt, str)
    )


class A4PCredentialStore(Protocol):
    def save(self, record: UserCredentialRecord) -> None:
        """Persist or replace a user credential record."""

    def update(
        self,
        credential_id: str,
        mutator: Callable[
            [UserCredentialRecord | None], UserCredentialRecord | None
        ],
    ) -> UserCredentialRecord | None:
        """Read, mutate and persist one record atomically.

        ``mutator`` receives the record as it exists *at that moment* and
        returns the record to persist, or ``None`` to leave the store
        untouched. Implementations must keep the whole read-modify-write cycle
        inside their exclusive critical section, so callers no longer have to
        re-persist a snapshot they read earlier (which would silently roll back
        values written by another process in between).
        """

    def add_unique(
        self,
        record: UserCredentialRecord,
        matches: Callable[[UserCredentialRecord], bool],
    ) -> tuple[UserCredentialRecord, bool]:
        """Insert ``record`` unless an existing record matches, atomically.

        ``matches`` is evaluated against the records as they exist *at that
        moment*, inside the same critical section as the insert, and returns
        whether a record already represents the same credential (for Ed25519:
        same signature method and public key). Returns the record that is now
        stored plus whether this call created it, so two concurrent
        registrations of one key produce exactly one record and only one
        ``created=True`` answer.
        """

    def get(self, credential_id: str) -> UserCredentialRecord | None:
        """Return one credential record by credential id."""

    def list_for_user(self, user_id: str) -> list[UserCredentialRecord]:
        """Return all credential records registered for a user."""

    def list_all(self) -> list[UserCredentialRecord]:
        """Return all credential records."""


_REQUIRED_STORE_METHODS = ("save", "get", "list_for_user", "list_all")
_StoreT = TypeVar("_StoreT", bound=A4PCredentialStore)


class CredentialStoreCapabilityError(TypeError):
    """Raised when a credential store cannot provide an operation we rely on."""


def require_atomic_credential_store(store: _StoreT) -> _StoreT:
    """Fail at wiring time when *store* cannot do an atomic read-modify-write.

    ``update()`` is what keeps the WebAuthn sign counter from being rolled back
    by a stale snapshot, so it is part of the contract now. Checking here (when
    the verifier is configured) turns a store written against the old
    ``save``/``get``/``list_*`` contract into a clear configuration error
    instead of an ``AttributeError`` on the first signature verification.
    """
    missing = [
        name
        for name in (*_REQUIRED_STORE_METHODS, "update")
        if not callable(getattr(store, name, None))
    ]
    if missing:
        raise CredentialStoreCapabilityError(
            f"{type(store).__name__} cannot be used as a WebAuthn credential store: "
            f"missing {', '.join(missing)}. Implement update(credential_id, mutator) "
            "so the sign-count read-modify-write stays atomic, or wrap a store that "
            "predates update() in LegacyCredentialStoreAdapter to opt into the "
            "non-atomic compatibility behaviour."
        )
    return store


def update_credential(
    store: A4PCredentialStore,
    credential_id: str,
    mutator: Callable[
        [UserCredentialRecord | None], UserCredentialRecord | None
    ],
) -> UserCredentialRecord | None:
    """Call ``store.update()``, reporting a missing implementation explicitly."""
    updater = getattr(store, "update", None)
    if not callable(updater):
        raise CredentialStoreCapabilityError(
            f"{type(store).__name__} does not implement update(); an atomic "
            "read-modify-write is required to update WebAuthn sign counts without "
            "rolling them back across processes."
        )
    return updater(credential_id, mutator)


def _add_unique_implementation(
    store: A4PCredentialStore,
) -> Callable[
    [UserCredentialRecord, Callable[[UserCredentialRecord], bool]],
    tuple[UserCredentialRecord, bool],
]:
    adder = getattr(store, "add_unique", None)
    if not callable(adder):
        raise CredentialStoreCapabilityError(
            f"{type(store).__name__} does not implement add_unique(); registering a "
            "credential must evaluate the duplicate check and write the record in one "
            "atomic step, otherwise two concurrent registrations of the same key leave "
            "two credential records behind. Implement add_unique(record, matches), or "
            "wrap a store that predates it in LegacyCredentialStoreAdapter to opt into "
            "the non-atomic compatibility behaviour."
        )
    return adder


def require_unique_registration_store(store: _StoreT) -> _StoreT:
    """Fail at wiring time when *store* cannot insert a credential atomically.

    Ed25519 registration is idempotent per public key: it looks for an existing
    record and only then writes. Checking the capability when the method is
    configured turns a store written against the old contract into a clear
    configuration error instead of a duplicate credential on a concurrent
    retry.
    """
    _add_unique_implementation(store)
    return store


def add_unique_credential(
    store: A4PCredentialStore,
    record: UserCredentialRecord,
    matches: Callable[[UserCredentialRecord], bool],
) -> tuple[UserCredentialRecord, bool]:
    """Call ``store.add_unique()``, reporting a missing implementation explicitly."""
    adder = _add_unique_implementation(store)
    if not _valid_record(record):
        raise ValueError("Invalid credential record")
    return adder(record, matches)


class LegacyCredentialStoreAdapter:
    """Migration path for credential stores written before ``update()`` existed.

    The adapter implements ``update()`` as ``get()`` + ``save()`` so existing
    custom stores keep working. That read-modify-write is only as atomic as the
    wrapped store: two processes can still interleave and roll the sign counter
    back. Wrap a legacy store explicitly when accepting that limitation is a
    conscious choice, and implement a real ``update()`` when it is not.
    """

    def __init__(self, store: A4PCredentialStore) -> None:
        missing = [
            name
            for name in _REQUIRED_STORE_METHODS
            if not callable(getattr(store, name, None))
        ]
        if missing:
            raise CredentialStoreCapabilityError(
                f"{type(store).__name__} cannot be adapted: missing {', '.join(missing)}"
            )
        self._store = store

    def save(self, record: UserCredentialRecord) -> None:
        self._store.save(record)

    def get(self, credential_id: str) -> UserCredentialRecord | None:
        return self._store.get(credential_id)

    def list_for_user(self, user_id: str) -> list[UserCredentialRecord]:
        return self._store.list_for_user(user_id)

    def list_all(self) -> list[UserCredentialRecord]:
        return self._store.list_all()

    def update(
        self,
        credential_id: str,
        mutator: Callable[
            [UserCredentialRecord | None], UserCredentialRecord | None
        ],
    ) -> UserCredentialRecord | None:
        updated = mutator(self._store.get(credential_id))
        if updated is None:
            return None
        if not _valid_record(updated):
            raise ValueError("Invalid credential record")
        if updated.credentialId != credential_id:
            raise ValueError(
                "update() must not change credentialId "
                f"({credential_id!r} -> {updated.credentialId!r})"
            )
        self._store.save(updated)
        return updated

    def add_unique(
        self,
        record: UserCredentialRecord,
        matches: Callable[[UserCredentialRecord], bool],
    ) -> tuple[UserCredentialRecord, bool]:
        """Check-then-write through the wrapped store, which is not atomic.

        The adapter exists so a legacy store keeps working; two concurrent
        registrations of one key can still both pass the check and store two
        records. Implement ``add_unique()`` on the store to close that window.
        """
        if not _valid_record(record):
            raise ValueError("Invalid credential record")
        for existing in self._store.list_all():
            if matches(existing):
                return existing, False
        self._store.save(record)
        return record, True


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class InMemoryCredentialStore:
    def __init__(self, records: list[UserCredentialRecord] | None = None) -> None:
        self._records: dict[str, UserCredentialRecord] = {}
        self._lock = threading.Lock()
        for record in records or []:
            self.save(record)

    def save(self, record: UserCredentialRecord) -> None:
        with self._lock:
            self._records[record.credentialId] = record

    def update(
        self,
        credential_id: str,
        mutator: Callable[
            [UserCredentialRecord | None], UserCredentialRecord | None
        ],
    ) -> UserCredentialRecord | None:
        with self._lock:
            updated = mutator(self._records.get(credential_id))
            if updated is None:
                return None
            if not _valid_record(updated):
                raise ValueError("Invalid credential record")
            self._records[updated.credentialId] = updated
            return updated

    def add_unique(
        self,
        record: UserCredentialRecord,
        matches: Callable[[UserCredentialRecord], bool],
    ) -> tuple[UserCredentialRecord, bool]:
        if not _valid_record(record):
            raise ValueError("Invalid credential record")
        with self._lock:
            for existing in self._records.values():
                if matches(existing):
                    return existing, False
            self._records[record.credentialId] = record
            return record, True

    def get(self, credential_id: str) -> UserCredentialRecord | None:
        with self._lock:
            return self._records.get(credential_id)

    def list_for_user(self, user_id: str) -> list[UserCredentialRecord]:
        with self._lock:
            return [record for record in self._records.values() if record.userId == user_id]

    def list_all(self) -> list[UserCredentialRecord]:
        with self._lock:
            return list(self._records.values())

class JsonFileCredentialStore(InMemoryCredentialStore):
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        super().__init__()
        self._refresh()

    def save(self, record: UserCredentialRecord) -> None:
        if not _valid_record(record):
            raise ValueError("Invalid credential record")
        with self._lock, _exclusive_file_lock(self._lock_path()):
            payload = self._read_payload_checked()
            items = payload["credentials"]
            serialized_record = asdict(record)
            for index in range(len(items) - 1, -1, -1):
                item = items[index]
                if isinstance(item, dict) and item.get("credentialId") == record.credentialId:
                    items[index] = {**item, **serialized_record}
                    break
            else:
                items.append(serialized_record)
            self._flush(payload)

    def update(
        self,
        credential_id: str,
        mutator: Callable[
            [UserCredentialRecord | None], UserCredentialRecord | None
        ],
    ) -> UserCredentialRecord | None:
        """Read, mutate and flush one record while holding the cross-process lock.

        The caller-provided ``mutator`` sees the record as stored on disk at
        that moment, so a value another process wrote between the caller's own
        ``get()`` and this call is never overwritten with a stale snapshot.
        """
        with self._lock, _exclusive_file_lock(self._lock_path()):
            payload = self._read_payload_checked()
            items = payload["credentials"]
            index = None
            current = None
            for candidate in range(len(items) - 1, -1, -1):
                item = items[candidate]
                if isinstance(item, dict) and item.get("credentialId") == credential_id:
                    index = candidate
                    current = self._record_from_item(item)
                    break
            updated = mutator(current)
            if updated is None:
                return None
            if not _valid_record(updated):
                raise ValueError("Invalid credential record")
            if updated.credentialId != credential_id:
                raise ValueError(
                    "update() must not change credentialId "
                    f"({credential_id!r} -> {updated.credentialId!r})"
                )
            serialized_record = asdict(updated)
            if index is None:
                items.append(serialized_record)
            else:
                items[index] = {**items[index], **serialized_record}
            self._flush(payload)
            self._records[updated.credentialId] = updated
            return updated

    def add_unique(
        self,
        record: UserCredentialRecord,
        matches: Callable[[UserCredentialRecord], bool],
    ) -> tuple[UserCredentialRecord, bool]:
        """Check for a duplicate and insert while holding the file lock.

        The inherited in-memory check would only see this instance's cached
        records, and another process may have registered the same key since the
        last refresh, so the check runs against the freshly read payload inside
        the same critical section as the append.
        """
        if not _valid_record(record):
            raise ValueError("Invalid credential record")
        with self._lock, _exclusive_file_lock(self._lock_path()):
            payload = self._read_payload_checked()
            items = payload["credentials"]
            for item in items:
                existing = self._record_from_item(item)
                if existing is not None and matches(existing):
                    return existing, False
            items.append(asdict(record))
            self._flush(payload)
            self._records[record.credentialId] = record
            return record, True

    def _lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def get(self, credential_id: str) -> UserCredentialRecord | None:
        self._refresh()
        return super().get(credential_id)

    def list_for_user(self, user_id: str) -> list[UserCredentialRecord]:
        self._refresh()
        return super().list_for_user(user_id)

    def list_all(self) -> list[UserCredentialRecord]:
        self._refresh()
        return super().list_all()

    def _read_payload(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"schemaVersion": CREDENTIAL_STORE_SCHEMA_VERSION, "credentials": []}
        if not isinstance(raw, dict) or raw.get("schemaVersion") != CREDENTIAL_STORE_SCHEMA_VERSION:
            raise CredentialStoreFormatError(
                "Unsupported credential store format; delete the old credential file "
                "and register credentials again"
            )
        if not isinstance(raw.get("credentials"), list):
            raise CredentialStoreFormatError("Credential store 'credentials' must be a list")
        return raw

    def _read_payload_checked(self) -> dict[str, Any]:
        try:
            return self._read_payload()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CredentialStoreFormatError(
                f"Invalid JSON in credential store {self.path}; restore the file from a backup"
            ) from exc

    @staticmethod
    def _record_from_item(item: Any) -> UserCredentialRecord | None:
        if not isinstance(item, dict):
            return None
        try:
            record = UserCredentialRecord(**{
                key: value for key, value in item.items()
                if key in _CREDENTIAL_RECORD_FIELDS
            })
        except TypeError:
            return None
        return record if _valid_record(record) else None

    def _load_records(self) -> dict[str, UserCredentialRecord]:
        try:
            payload = self._read_payload()
        except (json.JSONDecodeError, UnicodeDecodeError):
            _logger.error("Invalid JSON in credential store %s; no credentials loaded", self.path)
            return {}
        records = {}
        for index, item in enumerate(payload["credentials"]):
            record = self._record_from_item(item)
            if record is not None:
                records[record.credentialId] = record
                continue
            _logger.warning("Skipping invalid credential record at index %d in %s", index, self.path)
        return records

    def _refresh(self) -> None:
        with self._lock:
            self._records = self._load_records()

    def _flush(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                json.dump(
                    payload,
                    temporary_file,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            for attempt in range(REPLACE_RETRY_ATTEMPTS):
                try:
                    os.replace(temporary_path, self.path)
                except PermissionError as exc:
                    # Windows reports a sharing violation while another process
                    # still holds the target open; retry briefly instead of
                    # failing an otherwise valid write.
                    if attempt + 1 >= REPLACE_RETRY_ATTEMPTS:
                        raise CredentialStoreLockError(
                            f"Could not replace credential store {self.path} after "
                            f"{REPLACE_RETRY_ATTEMPTS} attempts; another process keeps it open"
                        ) from exc
                    time.sleep(LOCK_RETRY_INTERVAL_SECONDS * (attempt + 1))
                else:
                    break
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


__all__ = [
    "A4PCredentialStore",
    "CredentialStoreCapabilityError",
    "CredentialStoreLockError",
    "CREDENTIAL_STORE_SCHEMA_VERSION",
    "CredentialStoreFormatError",
    "InMemoryCredentialStore",
    "JsonFileCredentialStore",
    "LegacyCredentialStoreAdapter",
    "UserCredentialRecord",
    "add_unique_credential",
    "require_atomic_credential_store",
    "require_unique_registration_store",
    "update_credential",
    "utc_now_iso",
]
