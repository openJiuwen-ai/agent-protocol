"""Audit log: required events appear; plaintext token NEVER does."""

from __future__ import annotations

import json
import re


def _read_audit(client_pair) -> list[dict]:
    """Convenience: yield parsed JSONL entries from the live store's audit log.

    Lazy import: ``lite_app`` wipes ``a2x_registry.*`` from ``sys.modules``
    and re-imports after monkeypatching, so any top-level import of
    ``a2x_registry.auth.deps`` would bind to the WRONG (pre-wipe) module
    instance — whose ``_store`` was never set by the fixture. Re-import
    here to bind to the freshly-loaded module.
    """
    from a2x_registry.auth.deps import get_auth_store
    store = get_auth_store()
    assert store is not None, "auth_initialized_app didn't inject a store"
    path = store.data_dir / "audit.log"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").strip().splitlines():
        if line:
            out.append(json.loads(line))
    return out


def test_principal_and_key_created_events(auth_initialized_app, admin_headers, auth_dataset):
    client, _ = auth_initialized_app
    client.post(
        "/api/auth/principals",
        json={"handle": "audit-target", "role": "user", "namespaces": [auth_dataset]},
        headers=admin_headers,
    )
    events = [e["event"] for e in _read_audit(auth_initialized_app)]
    assert "principal.created" in events
    # At least 2 key.created: one for bootstrap + one for this principal.
    assert events.count("key.created") >= 2


def test_auth_failed_event_on_bad_token(auth_initialized_app, auth_dataset):
    client, _ = auth_initialized_app
    client.get(
        f"/api/datasets/{auth_dataset}/services",
        headers={"Authorization": "Bearer a2x_pat_obviously_bogus_value"},
    )
    audit = _read_audit(auth_initialized_app)
    fails = [e for e in audit if e.get("event") == "auth.failed"]
    assert fails, "no auth.failed event recorded"
    assert any(e.get("reason") in ("invalid_token", "wrong_prefix") for e in fails)


def test_permission_denied_event_on_cross_namespace(
    auth_initialized_app, auth_dataset, provider_token_other_ns,
):
    client, _ = auth_initialized_app
    token_other, _ = provider_token_other_ns
    headers_other = {"Authorization": f"Bearer {token_other}"}
    client.get(f"/api/datasets/{auth_dataset}/services", headers=headers_other)
    audit = _read_audit(auth_initialized_app)
    denies = [e for e in audit if e.get("event") == "permission.denied"]
    assert any(e.get("reason") == "namespace_out_of_scope" for e in denies)


def test_audit_log_never_contains_plaintext_tokens(
    auth_initialized_app, admin_headers, auth_dataset
):
    """Defense-in-depth: scan the whole audit.log for the a2x_pat_ regex."""
    client, _ = auth_initialized_app
    # Generate as much traffic as possible (creates, failed auths, role denials).
    client.post(
        "/api/auth/principals",
        json={"handle": "scan-target", "role": "user", "namespaces": [auth_dataset]},
        headers=admin_headers,
    )
    client.get(
        f"/api/datasets/{auth_dataset}/services",
        headers={"Authorization": "Bearer a2x_pat_definitely_not_real_abcdefghij"},
    )
    from a2x_registry.auth.deps import get_auth_store
    store = get_auth_store()
    audit = (store.data_dir / "audit.log").read_text(encoding="utf-8")
    # 40+ chars after the prefix == matches a real token. 12 chars == key_prefix
    # which we DO log (intentionally). Use a length threshold to distinguish.
    matches = re.findall(r"a2x_pat_[A-Za-z0-9_-]{20,}", audit)
    assert not matches, f"audit.log leaks token-like material: {matches!r}"


def test_write_operations_are_audited_with_principal_and_request_id(
    auth_initialized_app, admin_headers, auth_dataset,
):
    client, _ = auth_initialized_app
    headers = {**admin_headers, "X-Request-ID": "req-write-audit-1"}
    r = client.post(
        f"/api/datasets/{auth_dataset}/services/generic",
        json={"name": "audit-svc", "description": "audit test"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.headers.get("X-Request-ID") == "req-write-audit-1"
    service_id = r.json()["service_id"]

    r = client.put(
        f"/api/datasets/{auth_dataset}/services/{service_id}",
        json={"description": "updated"},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text

    r = client.delete(
        f"/api/datasets/{auth_dataset}/services/{service_id}",
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text

    r = client.delete(
        f"/api/datasets/{auth_dataset}/services/{service_id}",
        headers=admin_headers,
    )
    assert r.status_code == 404, r.text

    writes = [e for e in _read_audit(auth_initialized_app) if e.get("event") == "registry.write"]
    assert len(writes) >= 4
    first = next(e for e in writes if e.get("request_id") == "req-write-audit-1")
    assert first["principal_id"]
    assert first["method"] == "POST"
    assert first["route"].endswith("/services/generic")
    assert first["dataset"] == auth_dataset
    assert first["status_code"] == 200
    assert first["result"] == "success"

    routes = {(e["method"], e["route"], e["result"]) for e in writes}
    assert ("PUT", "/api/datasets/{dataset}/services/{service_id}", "success") in routes
    assert ("DELETE", "/api/datasets/{dataset}/services/{service_id}", "success") in routes
    assert ("DELETE", "/api/datasets/{dataset}/services/{service_id}", "error") in routes
    assert any(e["status_code"] == 404 and e["result"] == "error" for e in writes)
    assert all("token" not in json.dumps(e).lower() for e in writes)


def test_write_audit_does_not_record_body_or_tokens(
    auth_initialized_app, admin_headers, auth_dataset,
):
    client, _ = auth_initialized_app
    marker = "super-secret-body-marker"
    r = client.post(
        f"/api/datasets/{auth_dataset}/services/generic",
        json={"name": "leak-check", "description": marker},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    from a2x_registry.auth.deps import get_auth_store
    store = get_auth_store()
    assert store is not None
    raw = (store.data_dir / "audit.log").read_text(encoding="utf-8")
    assert marker not in raw
    assert "Bearer " not in raw


def test_auth_key_write_operations_emit_registry_write_audit(
    auth_initialized_app, admin_headers,
):
    client, _ = auth_initialized_app
    headers = {**admin_headers, "X-Request-ID": "req-auth-key-write-1"}
    created = client.post(
        "/api/auth/keys",
        json={"name": "audit-key"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    token = created.json()["token"]
    key_id = created.json()["key_id"]

    revoked = client.delete(f"/api/auth/keys/{key_id}", headers=admin_headers)
    assert revoked.status_code == 200, revoked.text

    audit = _read_audit(auth_initialized_app)
    events = [e["event"] for e in audit]
    assert "key.created" in events
    assert "key.revoked" in events

    writes = [e for e in audit if e.get("event") == "registry.write"]
    created_write = next(
        e for e in writes if e.get("request_id") == "req-auth-key-write-1"
    )
    assert created_write["method"] == "POST"
    assert created_write["route"] == "/api/auth/keys"
    assert created_write["status_code"] == 201
    assert created_write["result"] == "success"
    assert created_write["principal_id"]
    assert any(
        e["method"] == "DELETE"
        and e["route"] == "/api/auth/keys/{key_id}"
        and e["status_code"] == 200
        and e["result"] == "success"
        for e in writes
    )
    raw = json.dumps(audit)
    assert token not in raw
