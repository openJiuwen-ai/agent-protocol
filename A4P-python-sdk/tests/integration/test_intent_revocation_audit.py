from __future__ import annotations

import asyncio
import json

import pytest

from a4p import (
    A4PClient,
    A4PProtocolError,
    InMemoryIntentAuditSink,
    IntentAuditError,
    IntentTokenRevocationError,
    JsonlIntentAuditSink,
    SQLiteIntentTokenUsageStore,
    approve_user_mandate,
)
from a4p.http_server import A4PHTTPServer
from tests.support import ExplicitEd25519A4PServer as A4PServer
from tests.support import sign_user_mandate


async def _issue_token(server: A4PServer, *, actions=None):
    prepared = await server.prepare_intent_authorization(
        {
            "agentId": "agent-1",
            "userId": "user-1",
            "intent": {
                "actions": actions or [{"name": "delete_note", "params": {"note_id": "*"}}],
                "executionPolicy": {"maxExecutions": 2},
            },
            "validitySeconds": 60,
        }
    )
    assert prepared.mandate is not None, prepared
    completed = await server.complete_intent_authorization(
        {"signedMandate": sign_user_mandate(prepared.mandate)}
    )
    assert completed.approved is True, completed
    assert completed.intentToken is not None
    return completed.intentToken


def test_intent_lifecycle_audit_and_revocation() -> None:
    async def run():
        sink = InMemoryIntentAuditSink()
        server = A4PServer(intent_audit_sink=sink)
        token = await _issue_token(server)
        request = {
            "token": token,
            "expected": {"action": "delete_note", "params": {"note_id": "secret-note-1"}},
        }
        verified = await server.verify_intent_token(request)
        assert verified.valid is True, verified

        revoked = server.revoke_intent_token(token["tokenId"], reason="user complaint")
        assert revoked["tokenId"] == token["tokenId"]
        after = await server.verify_intent_token(
            {
                "token": token,
                "expected": {"action": "delete_note", "params": {"note_id": "secret-note-2"}},
            }
        )
        assert after.valid is False
        assert after.code == "TOKEN_REVOKED"
        events = sink.events
        event_names = [event["event"] for event in events]
        assert event_names[:3] == ["intent.prepare", "intent.complete", "intent.verify"]
        assert "intent.revoke" in event_names
        verified_event = next(e for e in events if e["event"] == "intent.verify" and e["valid"] is True)
        assert verified_event["action"] == "delete_note"
        assert len(verified_event["paramsHash"]) == 64
        assert "secret-note-1" not in json.dumps(events, ensure_ascii=False)
        revoke_event = next(e for e in events if e["event"] == "intent.revoke")
        assert revoke_event["tokenId"] == token["tokenId"]
        assert revoke_event["reason"] == "user complaint"

    asyncio.run(run())


def test_revoke_mandate_blocks_all_tokens_and_persists_across_restart(tmp_path) -> None:
    path = tmp_path / "usage.sqlite3"

    async def run():
        server = A4PServer(intent_token_usage_store=SQLiteIntentTokenUsageStore(path))
        token = await _issue_token(server)
        mandate_id = token["mandateId"]
        revoked = server.revoke_intent_mandate(mandate_id, reason="intent withdrawn")
        assert revoked["mandateId"] == mandate_id

        restarted = A4PServer(intent_token_usage_store=SQLiteIntentTokenUsageStore(path))
        result = await restarted.verify_intent_token(
            {"token": token, "expected": {"action": "delete_note", "params": {"note_id": "n1"}}}
        )
        assert result.valid is False
        assert result.code == "TOKEN_REVOKED"

    asyncio.run(run())


def test_revocation_requires_store_support_and_audit_failure_is_fail_closed(tmp_path) -> None:
    class NoRevocationStore:
        def __init__(self) -> None:
            self.inner = SQLiteIntentTokenUsageStore(tmp_path / "inner.sqlite3")

        def consume(self, *, token_id, max_executions, expire_at_epoch):
            return self.inner.consume(
                token_id=token_id, max_executions=max_executions, expire_at_epoch=expire_at_epoch
            )

    async def no_revocation():
        server = A4PServer(intent_token_usage_store=NoRevocationStore())
        token = await _issue_token(server)
        verified = await server.verify_intent_token(
            {"token": token, "expected": {"action": "delete_note", "params": {"note_id": "n1"}}}
        )
        assert verified.valid is True
        with pytest.raises(IntentTokenRevocationError):
            server.revoke_intent_token(token["tokenId"])

    asyncio.run(no_revocation())

    class FailingSink:
        def record(self, event):
            raise OSError("disk full")

    async def audit_failure():
        server = A4PServer(require_user_signature=False, intent_audit_sink=FailingSink())
        with pytest.raises(IntentAuditError) as exc_info:
            await server.prepare_intent_authorization(
                {
                    "agentId": "agent-1",
                    "userId": "user-1",
                    "intent": {"actions": [{"name": "read_note", "params": {}}]},
                }
            )
        assert exc_info.value.code == "INTENT_AUDIT_UNAVAILABLE"
        assert not server._intent._pending

    asyncio.run(audit_failure())


def test_jsonl_audit_sink_writes_structured_lines(tmp_path) -> None:
    path = tmp_path / "audit" / "intent.jsonl"

    async def run():
        server = A4PServer(intent_audit_sink=JsonlIntentAuditSink(path))
        token = await _issue_token(server)
        await server.verify_intent_token(
            {"token": token, "expected": {"action": "delete_note", "params": {"note_id": "private"}}}
        )
        server.revoke_intent_token(token["tokenId"], reason="cleanup")

    asyncio.run(run())
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [line["event"] for line in lines] == [
        "intent.prepare",
        "intent.complete",
        "intent.verify",
        "intent.revoke",
    ]
    assert "private" not in path.read_text(encoding="utf-8")


def test_http_revocation_endpoint_requires_auth_and_revokes_token() -> None:
    async def authenticate(authorization: str) -> str | None:
        return "admin-1" if authorization == "Bearer admin-token" else None

    async def run():
        http_server = A4PHTTPServer(
            A4PServer(require_user_signature=False),
            host="127.0.0.1",
            port=0,
            authenticate_revocation=authenticate,
        )
        await http_server.start()
        try:
            prepare_status, prepared = await http_server._dispatch(
                "/a4p/v1/intent-authorizations/prepare",
                {
                    "agentId": "agent-1",
                    "userId": "user-1",
                    "intent": {"actions": [{"name": "read_note", "params": {}}]},
                },
            )
            complete_status, completed = await http_server._dispatch(
                "/a4p/v1/intent-authorizations/complete",
                {"signedMandate": approve_user_mandate(prepared["mandate"])},
            )
            assert (prepare_status, complete_status) == (200, 200)
            token = completed["intentToken"]

            unauthorized_status, unauthorized = await http_server._dispatch(
                "/a4p/v1/intent-tokens/revoke", {"tokenId": token["tokenId"]}
            )
            assert unauthorized_status == 401
            assert unauthorized["error"] == "revocation_authentication_required"

            bad_status, _ = await http_server._dispatch(
                "/a4p/v1/intent-tokens/revoke", {}, authorization="Bearer admin-token"
            )
            assert bad_status == 400

            client = A4PClient(
                base_url=f"http://127.0.0.1:{http_server.port}",
                timeout=5,
                revocation_authorization="Bearer admin-token",
            )
            revoked = await client.revoke_intent_token(
                {"tokenId": token["tokenId"], "reason": "admin revoke"}
            )
            assert revoked["revoked"] is True
            assert revoked["token"]["tokenId"] == token["tokenId"]

            verify_status, verified = await http_server._dispatch(
                "/a4p/v1/intent-tokens/verify",
                {
                    "token": token,
                    "expected": {"action": "read_note", "params": {}},
                },
            )
            assert verify_status == 200
            assert verified["valid"] is False
            assert verified["code"] == "TOKEN_REVOKED"
        finally:
            await http_server.stop()

    asyncio.run(run())


def test_revoke_mandate_maps_issued_token_for_token_only_query(tmp_path) -> None:
    path = tmp_path / "usage.sqlite3"
    store = SQLiteIntentTokenUsageStore(path)

    async def run():
        server = A4PServer(intent_token_usage_store=store)
        token = await _issue_token(server)
        server.revoke_intent_mandate(token["mandateId"], reason="withdrawn")
        return token

    token = asyncio.run(run())
    assert store.is_revoked(token_id=token["tokenId"]) is True
    status = store.get_revocation(token_id=token["tokenId"])
    assert status is not None and status["scope"] == "mandate"


def test_revocation_store_without_query_fails_closed(tmp_path) -> None:
    class RevokeOnlyStore:
        def __init__(self) -> None:
            self.inner = SQLiteIntentTokenUsageStore(tmp_path / "inner.sqlite3")

        def consume(self, *, token_id, max_executions, expire_at_epoch):
            return self.inner.consume(
                token_id=token_id, max_executions=max_executions, expire_at_epoch=expire_at_epoch
            )

        def revoke_token(self, token_id, *, reason=""):
            return {"tokenId": token_id, "mandateId": "", "revokedAt": 1, "reason": reason}

        def revoke_mandate(self, mandate_id, *, reason=""):
            return {"mandateId": mandate_id, "revokedAt": 1, "reason": reason}

    async def run():
        server = A4PServer(intent_token_usage_store=RevokeOnlyStore())
        token = await _issue_token(server)
        verified = await server.verify_intent_token(
            {"token": token, "expected": {"action": "delete_note", "params": {"note_id": "n1"}}}
        )
        assert verified.valid is False
        assert verified.code == "TOKEN_REVOCATION_STORE_ERROR"
        with pytest.raises(IntentTokenRevocationError):
            server.revoke_intent_token(token["tokenId"])

    asyncio.run(run())


def test_complete_audit_failure_keeps_pending_authorization_retryable() -> None:
    class CompleteFailOnceSink:
        def __init__(self) -> None:
            self.failed = False
            self.events = []

        def record(self, event):
            if event.get("event") == "intent.complete" and not self.failed:
                self.failed = True
                raise OSError("disk full")
            self.events.append(dict(event))

    async def run():
        sink = CompleteFailOnceSink()
        server = A4PServer(intent_audit_sink=sink)
        prepared = await server.prepare_intent_authorization(
            {
                "agentId": "agent-1",
                "userId": "user-1",
                "intent": {
                    "actions": [{"name": "delete_note", "params": {"note_id": "*"}}],
                    "executionPolicy": {"maxExecutions": 2},
                },
                "validitySeconds": 60,
            }
        )
        signed = sign_user_mandate(prepared.mandate)
        with pytest.raises(IntentAuditError):
            await server.complete_intent_authorization({"signedMandate": signed})
        assert len(server._intent._pending) == 1
        completed = await server.complete_intent_authorization({"signedMandate": signed})
        assert completed.approved is True
        assert completed.intentToken is not None
        assert not server._intent._pending

    asyncio.run(run())


def test_http_revocation_records_principal_in_audit() -> None:
    sink = InMemoryIntentAuditSink()

    async def authenticate(authorization: str) -> str | None:
        return "admin-1" if authorization == "Bearer admin-token" else None

    async def run():
        server = A4PServer(require_user_signature=False, intent_audit_sink=sink)
        http_server = A4PHTTPServer(
            server, host="127.0.0.1", port=0, authenticate_revocation=authenticate
        )
        status, prepared = await http_server._dispatch(
            "/a4p/v1/intent-authorizations/prepare",
            {
                "agentId": "agent-1",
                "userId": "user-1",
                "intent": {"actions": [{"name": "read_note", "params": {}}]},
            },
        )
        assert status == 200
        status, completed = await http_server._dispatch(
            "/a4p/v1/intent-authorizations/complete",
            {"signedMandate": approve_user_mandate(prepared["mandate"])},
        )
        assert status == 200
        status, _ = await http_server._dispatch(
            "/a4p/v1/intent-tokens/revoke",
            {"tokenId": completed["intentToken"]["tokenId"]},
            authorization="Bearer admin-token",
        )
        assert status == 200

    asyncio.run(run())
    revoke_events = [e for e in sink.events if e["event"] == "intent.revoke"]
    assert revoke_events and revoke_events[-1]["revokedBy"] == "admin-1"


def test_verify_audit_failure_refunds_consumed_execution_quota(tmp_path) -> None:
    class FailOnceVerifySink:
        def __init__(self) -> None:
            self.failed = False
            self.events = []

        def record(self, event):
            if event.get("event") == "intent.verify" and not self.failed:
                self.failed = True
                raise OSError("disk full")
            self.events.append(dict(event))

    async def run():
        store = SQLiteIntentTokenUsageStore(tmp_path / "usage.sqlite3")
        sink = FailOnceVerifySink()
        server = A4PServer(intent_token_usage_store=store, intent_audit_sink=sink)
        prepared = await server.prepare_intent_authorization(
            {
                "agentId": "agent-1",
                "userId": "user-1",
                "intent": {
                    "actions": [{"name": "delete_note", "params": {"note_id": "*"}}],
                    "executionPolicy": {"maxExecutions": 1},
                },
                "validitySeconds": 60,
            }
        )
        signed = sign_user_mandate(prepared.mandate)
        completed = await server.complete_intent_authorization({"signedMandate": signed})
        assert completed.approved is True
        request = {
            "token": completed.intentToken,
            "expected": {"action": "delete_note", "params": {"note_id": "n1"}},
        }
        with pytest.raises(IntentAuditError):
            await server.verify_intent_token(request)
        retried = await server.verify_intent_token(request)
        assert retried.valid is True, retried
        assert retried.matchedScope["usage"]["executionsUsed"] == 1
        assert retried.matchedScope["usage"]["executionsLimit"] == 1

    asyncio.run(run())
