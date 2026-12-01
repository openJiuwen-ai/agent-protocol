from __future__ import annotations

import errno
import json
import multiprocessing
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from a4p import credential_store
from a4p.credential_store import (
    CREDENTIAL_STORE_SCHEMA_VERSION,
    CredentialStoreCapabilityError,
    CredentialStoreFormatError,
    CredentialStoreLockError,
    JsonFileCredentialStore,
    LegacyCredentialStoreAdapter,
    UserCredentialRecord,
    require_atomic_credential_store,
    require_unique_registration_store,
)
from a4p.intent.usage_store import SQLiteIntentTokenUsageStore


def test_json_file_credential_store_persists_records(tmp_path) -> None:
    """JSON 凭据存储保存记录并重新打开后，应完整恢复凭据内容。"""
    path = tmp_path / "credentials.json"
    store = JsonFileCredentialStore(path)
    record = UserCredentialRecord(
        userId="demo-user",
        credentialId="cred-1",
        signatureMethod="webauthn",
        publicKey={"format": "cose", "value": "public-key"},
        details={
            "signCount": 1,
            "rpId": "localhost",
            "origin": "http://localhost:8970",
        },
    )

    store.save(record)
    store.save(replace(record, details={**record.details, "signCount": 2}))

    loaded = JsonFileCredentialStore(path).get("cred-1")
    assert loaded is not None
    assert loaded.details["signCount"] == 2
    assert loaded.userId == "demo-user"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schemaVersion"] == 2


def test_json_file_credential_store_refreshes_cross_process_records(tmp_path) -> None:
    """多个 JSON 凭据存储实例共享文件时，一个实例写入的记录应被另一个实例刷新读取。"""
    path = tmp_path / "credentials.json"
    server_store = JsonFileCredentialStore(path)
    authorizer_store = JsonFileCredentialStore(path)
    other_store = JsonFileCredentialStore(path)
    record = UserCredentialRecord(
        userId="demo-user",
        credentialId="cred-1",
        signatureMethod="webauthn",
        publicKey={"format": "cose", "value": "public-key"},
        details={"signCount": 1},
    )

    authorizer_store.save(record)

    loaded = server_store.get("cred-1")
    assert loaded is not None
    assert loaded.userId == "demo-user"
    assert [item.credentialId for item in server_store.list_for_user("demo-user")] == [
        "cred-1"
    ]
    other_store.save(replace(record, credentialId="cred-2"))
    assert {item.credentialId for item in authorizer_store.list_all()} == {
        "cred-1", "cred-2",
    }


@pytest.mark.parametrize("damaged", [b'{"schemaVersion": 2,', b"\xff"])
def test_json_file_credential_store_preserves_unreadable_file(
    tmp_path, caplog, damaged: bytes,
) -> None:
    path = tmp_path / "credentials.json"
    record = UserCredentialRecord("demo-user", "cred-1", "ed25519", {})
    original_store = JsonFileCredentialStore(path)
    original_store.save(record)
    backup = path.read_bytes()
    path.write_bytes(damaged)

    store = JsonFileCredentialStore(path)
    assert store.list_all() == []
    assert original_store.get("cred-1") is None
    assert "Invalid JSON in credential store" in caplog.text
    with pytest.raises(CredentialStoreFormatError, match="Invalid JSON"):
        store.save(record)
    assert path.read_bytes() == damaged

    path.write_bytes(backup)
    assert store.get("cred-1") == record


def test_json_file_credential_store_isolates_invalid_records(tmp_path, caplog) -> None:
    path = tmp_path / "credentials.json"
    valid = UserCredentialRecord("demo-user", "cred-1", "ed25519", {"x": "key"})
    path.write_text(
        json.dumps({
            "schemaVersion": CREDENTIAL_STORE_SCHEMA_VERSION,
            "credentials": [
                {**asdict(valid), "extension": "unrecognized"},
                {**asdict(valid), "credentialId": "bad-key", "publicKey": None},
                {**asdict(valid), "credentialId": "bad-details", "details": None},
                {"userId": "demo-user"},
                None,
            ],
        }),
        encoding="utf-8",
    )

    store = JsonFileCredentialStore(path)
    assert store.list_all() == [valid]
    assert "Skipping invalid credential record" in caplog.text

    updated = replace(valid, metadata={"label": "primary"})
    store.save(updated)
    assert store.list_all() == [updated]
    payload = json.loads(path.read_bytes())
    assert payload["credentials"][0]["extension"] == "unrecognized"
    assert payload["credentials"][1]["publicKey"] is None


def test_json_file_credential_store_keeps_previous_file_when_replace_fails(
    tmp_path, monkeypatch,
) -> None:
    path = tmp_path / "credentials.json"
    store = JsonFileCredentialStore(path)
    record = UserCredentialRecord("demo-user", "cred-1", "ed25519", {})
    store.save(record)
    previous = path.read_bytes()

    def fail_replace(source, destination) -> None:
        assert destination == path
        assert source.parent == path.parent
        assert path.read_bytes() == previous
        assert json.loads(source.read_bytes())["credentials"][0]["details"] == {"updated": True}
        raise OSError("replace interrupted")

    monkeypatch.setattr(credential_store.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace interrupted"):
        store.save(replace(record, details={"updated": True}))
    assert path.read_bytes() == previous
    # The cross-process lock sidecar is the only allowed extra artifact; the
    # interrupted write must not leave its temporary file behind.
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        "credentials.json",
        "credentials.json.lock",
    ]
    assert store.get("cred-1") == record


@pytest.mark.parametrize(
    "legacy_payload",
    [
        [],
        {"credentials": []},
        [{"userId": "demo-user", "credentialId": "legacy"}],
    ],
)
def test_json_file_credential_store_rejects_legacy_format(
    tmp_path,
    legacy_payload,
) -> None:
    """JSON 凭据存储读取旧版或非法顶层格式时，应明确拒绝而不是静默迁移。"""
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    with pytest.raises(
        CredentialStoreFormatError,
        match="delete the old credential file and register credentials again",
    ):
        JsonFileCredentialStore(path)


def test_sqlite_usage_store_consumes_atomically_across_connections(tmp_path) -> None:
    """多个 SQLite 用量存储连接并发消费同一 token 配额时，应原子计数且不超过上限。"""
    path = tmp_path / "usage.sqlite3"
    stores = [SQLiteIntentTokenUsageStore(path), SQLiteIntentTokenUsageStore(path)]
    expire_at_epoch = int(time.time()) + 60

    def consume(store: SQLiteIntentTokenUsageStore) -> tuple[bool, int]:
        return store.consume(
            token_id="token-1",
            max_executions=1,
            expire_at_epoch=expire_at_epoch,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(consume, stores))

    assert sorted(consumed for consumed, _used in results) == [False, True]
    assert [used for _consumed, used in results] == [1, 1]


def test_sqlite_usage_store_removes_expired_records(tmp_path) -> None:
    """SQLite 用量存储清理过期数据时，应删除过期记录并保留仍有效记录。"""
    path = tmp_path / "usage.sqlite3"
    store = SQLiteIntentTokenUsageStore(path)
    future = int(time.time()) + 60
    assert store.consume(
        token_id="expired-token", max_executions=1, expire_at_epoch=future
    ) == (True, 1)

    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "UPDATE intent_token_usage SET expire_at_epoch = 1 WHERE token_id = ?",
            ("expired-token",),
        )
        connection.commit()

    assert store.consume(
        token_id="active-token", max_executions=1, expire_at_epoch=future
    ) == (True, 1)
    with closing(sqlite3.connect(path)) as connection:
        row = connection.execute(
            "SELECT token_id FROM intent_token_usage WHERE token_id = ?",
            ("expired-token",),
        ).fetchone()
    assert row is None


def _save_many_records(store_path: str, tag: str, count: int) -> None:
    store = JsonFileCredentialStore(store_path)
    for index in range(count):
        store.save(UserCredentialRecord("demo-user", f"cred-{tag}-{index}", "ed25519", {}))


def _increment_sign_count(store_path: str, increments: int) -> None:
    store = JsonFileCredentialStore(store_path)

    def bump(record: UserCredentialRecord | None) -> UserCredentialRecord | None:
        assert record is not None
        return replace(
            record,
            details={**record.details, "signCount": int(record.details["signCount"]) + 1},
        )

    for _ in range(increments):
        store.update("cred-1", bump)
        time.sleep(0.002)


def _hold_lock_file(lock_path: str, ready_path: str, hold_seconds: float) -> None:
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        Path(ready_path).write_text("ready", encoding="utf-8")
        time.sleep(hold_seconds)
    finally:
        handle.close()


def _mp_context() -> multiprocessing.context.BaseContext:
    methods = multiprocessing.get_all_start_methods()
    return multiprocessing.get_context("fork" if "fork" in methods else "spawn")


def _run_processes(processes: list[multiprocessing.Process], timeout: float = 180.0) -> None:
    """启动子进程并收敛结果；超时先终止再失败，避免残留进程污染后续用例。"""
    for process in processes:
        process.start()
    try:
        for process in processes:
            process.join(timeout=timeout)
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
                pytest.fail(
                    f"worker {process.name} still alive after {timeout}s "
                    f"(exitcode={process.exitcode})"
                )
            assert process.exitcode == 0, (
                f"worker {process.name} exited with {process.exitcode}"
            )
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)


def test_json_file_credential_store_keeps_concurrent_cross_process_writes(tmp_path) -> None:
    """两个进程并发写同一凭据文件时，两份记录都必须保留。

    没有跨进程互斥时 save() 是读-改-写全量覆盖：两个进程读到同一快照，
    后写者会把先写者的记录整条抹掉（实测 4 进程 x 25 条只剩 26~33 条）。
    """
    path = tmp_path / "credentials.json"
    JsonFileCredentialStore(path).save(
        UserCredentialRecord("demo-user", "seed", "ed25519", {})
    )

    context = _mp_context()
    processes = [
        context.Process(target=_save_many_records, args=(str(path), tag, 40))
        for tag in ("alpha", "beta")
    ]
    _run_processes(processes)

    credential_ids = {
        record.credentialId for record in JsonFileCredentialStore(path).list_all()
    }
    expected = {"seed"} | {
        f"cred-{tag}-{index}" for tag in ("alpha", "beta") for index in range(40)
    }
    assert credential_ids == expected


def test_json_file_credential_store_update_prevents_signcount_rollback(tmp_path) -> None:
    """并发 update() 递增 signCount 时，最终值必须等于总递增次数。

    只锁 save() 不足以阻止回退：进程 A 读到 signCount=0 后进程 B 先写入 7，
    A 再用携带 0 的整条快照落盘就把 7 覆盖回旧值（issue #121 的 C 场景）。
    update() 在锁内重读磁盘记录，因此每次递增都基于最新值。
    """
    path = tmp_path / "credentials.json"
    JsonFileCredentialStore(path).save(
        UserCredentialRecord(
            "demo-user",
            "cred-1",
            "webauthn",
            {"format": "cose", "value": "public-key"},
            details={"signCount": 0},
        )
    )

    context = _mp_context()
    processes = [
        context.Process(target=_increment_sign_count, args=(str(path), 25))
        for _ in range(2)
    ]
    _run_processes(processes)

    record = JsonFileCredentialStore(path).get("cred-1")
    assert record is not None
    assert record.details["signCount"] == 50


def test_json_file_credential_store_update_leaves_store_untouched_on_none(tmp_path) -> None:
    """update() 的 mutator 返回 None 时既不落盘也不改动内存视图。"""
    path = tmp_path / "credentials.json"
    store = JsonFileCredentialStore(path)
    record = UserCredentialRecord("demo-user", "cred-1", "ed25519", {})
    store.save(record)
    before = path.read_bytes()

    assert store.update("cred-1", lambda current: None) is None
    assert path.read_bytes() == before
    assert store.get("cred-1") == record


def test_json_file_credential_store_update_rejects_credential_id_change(tmp_path) -> None:
    """update() 不允许借 mutator 改 credentialId，避免静默产生重复条目。"""
    path = tmp_path / "credentials.json"
    store = JsonFileCredentialStore(path)
    record = UserCredentialRecord("demo-user", "cred-1", "ed25519", {})
    store.save(record)

    with pytest.raises(ValueError, match="must not change credentialId"):
        store.update("cred-1", lambda current: replace(current, credentialId="cred-2"))
    assert [item.credentialId for item in store.list_all()] == ["cred-1"]


def test_json_file_credential_store_lock_timeout_is_reported_as_lock_error(
    tmp_path, monkeypatch,
) -> None:
    """锁被其它进程占用超过超时预算时，两个平台都抛 CredentialStoreLockError。"""
    path = tmp_path / "credentials.json"
    store = JsonFileCredentialStore(path)
    lock_path = path.with_name(path.name + ".lock")
    ready_path = tmp_path / "lock-ready"

    context = _mp_context()
    holder = context.Process(
        target=_hold_lock_file, args=(str(lock_path), str(ready_path), 30.0)
    )
    holder.start()
    try:
        deadline = time.monotonic() + 15
        while not ready_path.exists():
            if time.monotonic() > deadline:
                pytest.fail("lock holder never became ready")
            time.sleep(0.01)

        monkeypatch.setattr(credential_store, "LOCK_TIMEOUT_SECONDS", 0.3)
        with pytest.raises(CredentialStoreLockError):
            store.save(UserCredentialRecord("demo-user", "cred-1", "ed25519", {}))
    finally:
        holder.terminate()
        holder.join(timeout=10)


def test_json_file_credential_store_reports_replace_contention_as_lock_error(
    tmp_path, monkeypatch,
) -> None:
    """os.replace 重试耗尽后抛 CredentialStoreLockError，而不是原始 PermissionError。"""
    path = tmp_path / "credentials.json"
    store = JsonFileCredentialStore(path)
    record = UserCredentialRecord("demo-user", "cred-1", "ed25519", {})
    store.save(record)

    def fail_replace(source, destination) -> None:
        raise PermissionError(13, "sharing violation")

    monkeypatch.setattr(credential_store.os, "replace", fail_replace)
    monkeypatch.setattr(credential_store, "LOCK_RETRY_INTERVAL_SECONDS", 0.0)
    with pytest.raises(CredentialStoreLockError):
        store.save(replace(record, details={"updated": True}))


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PermissionError(errno.EACCES, "busy"), True),
        (BlockingIOError(errno.EAGAIN, "busy"), True),
        (OSError(errno.EBADF, "bad file descriptor"), False),
        (OSError(errno.ENOSPC, "no space left on device"), False),
    ],
)
def test_lock_contention_classifier_ignores_unrelated_os_errors(error, expected) -> None:
    """只有锁竞争类错误才按超时重试，坏句柄/磁盘满等必须立刻上抛。"""
    assert credential_store._is_lock_contention(error) is expected


class _LegacyCredentialStore:
    """只实现旧契约（save/get/list_*）的自定义存储，用于迁移路径验证。"""

    def __init__(self) -> None:
        self.records: dict[str, UserCredentialRecord] = {}

    def save(self, record: UserCredentialRecord) -> None:
        self.records[record.credentialId] = record

    def get(self, credential_id: str) -> UserCredentialRecord | None:
        return self.records.get(credential_id)

    def list_for_user(self, user_id: str) -> list[UserCredentialRecord]:
        return [record for record in self.records.values() if record.userId == user_id]

    def list_all(self) -> list[UserCredentialRecord]:
        return list(self.records.values())


def _webauthn_record(credential_id: str = "cred-1", sign_count: int = 5) -> UserCredentialRecord:
    return UserCredentialRecord(
        userId="user-1",
        credentialId=credential_id,
        signatureMethod="webauthn",
        publicKey={"format": "cose", "value": "pk"},
        details={"signCount": sign_count},
        createdAt="2026-01-01T00:00:00Z",
    )


def test_require_atomic_credential_store_names_the_missing_update() -> None:
    """缺少 update() 的旧存储在配置期就要报错，并指向迁移适配器。"""
    with pytest.raises(CredentialStoreCapabilityError) as excinfo:
        require_atomic_credential_store(_LegacyCredentialStore())

    message = str(excinfo.value)
    assert "update" in message
    assert "LegacyCredentialStoreAdapter" in message


def test_require_atomic_credential_store_accepts_builtin_stores(tmp_path) -> None:
    """内置实现（内存/JSON 文件）满足原子更新契约。"""
    assert require_atomic_credential_store(
        credential_store.InMemoryCredentialStore()
    ) is not None
    assert require_atomic_credential_store(
        JsonFileCredentialStore(tmp_path / "credentials.json")
    ) is not None


def test_legacy_credential_store_adapter_implements_atomic_update() -> None:
    """适配器用旧存储的 get/save 实现 update()，signCount 能被更新。"""
    legacy = _LegacyCredentialStore()
    adapter = LegacyCredentialStoreAdapter(legacy)
    assert require_atomic_credential_store(adapter) is adapter
    adapter.save(_webauthn_record())

    updated = adapter.update(
        "cred-1",
        lambda record: replace(record, details={**record.details, "signCount": 6}),
    )

    assert updated is not None
    assert updated.details["signCount"] == 6
    assert legacy.get("cred-1") is not None
    assert legacy.get("cred-1").details["signCount"] == 6


def test_legacy_credential_store_adapter_rejects_credential_id_change() -> None:
    """适配器与内置实现同语义：update() 不得改 credentialId。"""
    adapter = LegacyCredentialStoreAdapter(_LegacyCredentialStore())
    adapter.save(_webauthn_record())

    with pytest.raises(ValueError, match="must not change credentialId"):
        adapter.update("cred-1", lambda record: replace(record, credentialId="cred-2"))


def test_webauthn_method_validates_store_at_construction() -> None:
    """WebAuthn 方法在配置阶段校验后端能力，缺 update() 不再拖到验签时崩。"""
    from a4p.user_signature.webauthn import WebAuthnSignatureMethod

    with pytest.raises(CredentialStoreCapabilityError, match="update"):
        WebAuthnSignatureMethod(_LegacyCredentialStore())

    adapted = WebAuthnSignatureMethod(LegacyCredentialStoreAdapter(_LegacyCredentialStore()))
    assert isinstance(adapted.credential_store, LegacyCredentialStoreAdapter)


def test_require_unique_registration_store_names_the_missing_add_unique() -> None:
    """缺少 add_unique() 的旧存储在配置期报错，并指向迁移适配器。"""
    with pytest.raises(CredentialStoreCapabilityError) as excinfo:
        require_unique_registration_store(_LegacyCredentialStore())

    message = str(excinfo.value)
    assert "add_unique" in message
    assert "LegacyCredentialStoreAdapter" in message


def test_require_unique_registration_store_accepts_builtin_stores(tmp_path) -> None:
    """内置实现（内存/JSON 文件）都满足原子注册契约。"""
    assert require_unique_registration_store(
        credential_store.InMemoryCredentialStore()
    ) is not None
    assert require_unique_registration_store(
        JsonFileCredentialStore(tmp_path / "credentials.json")
    ) is not None


def test_legacy_credential_store_adapter_add_unique_is_best_effort() -> None:
    """适配器用旧存储的 list_all/save 实现 add_unique()：命中即返回，未命中才写入。"""
    legacy = _LegacyCredentialStore()
    adapter = LegacyCredentialStoreAdapter(legacy)
    record = _webauthn_record()

    def same_key(existing: UserCredentialRecord) -> bool:
        return existing.publicKey == record.publicKey

    stored, created = adapter.add_unique(record, same_key)
    again, created_again = adapter.add_unique(
        replace(record, credentialId="cred-2"), same_key
    )

    assert created is True
    assert stored.credentialId == "cred-1"
    assert created_again is False
    assert again.credentialId == "cred-1"
    assert len(legacy.records) == 1


def _invalid_record() -> UserCredentialRecord:
    """缺 userId 的记录：save() 会拒收，add_unique() 必须同样拒收。"""
    return UserCredentialRecord("", "cred-bad", "ed25519", {})


def test_in_memory_credential_store_add_unique_rejects_invalid_record() -> None:
    """add_unique() 是协议的一部分，非法记录不能以 created=True 写进内存。"""
    store = credential_store.InMemoryCredentialStore()

    with pytest.raises(ValueError, match="Invalid credential record"):
        store.add_unique(_invalid_record(), lambda existing: False)

    assert store.list_all() == []


def test_json_file_credential_store_add_unique_rejects_invalid_record(tmp_path) -> None:
    """add_unique() 与 save() 对齐：非法记录既不落盘也不进入内存视图。"""
    path = tmp_path / "credentials.json"
    store = JsonFileCredentialStore(path)

    with pytest.raises(ValueError, match="Invalid credential record"):
        store.add_unique(_invalid_record(), lambda existing: False)

    assert store.list_all() == []
    assert not path.exists()


def test_legacy_credential_store_adapter_add_unique_rejects_invalid_record() -> None:
    """适配器同样校验，避免把非法记录转交给底层旧存储。"""
    legacy = _LegacyCredentialStore()
    adapter = LegacyCredentialStoreAdapter(legacy)

    with pytest.raises(ValueError, match="Invalid credential record"):
        adapter.add_unique(_invalid_record(), lambda existing: False)

    assert legacy.records == {}
