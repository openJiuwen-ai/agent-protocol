"""Route mounting and OpenAPI deprecation contract for dataset-prefixed APIs.

- ``A2X_REGISTRY_MODE=appliance``: image/instance appliance deployments must
  not expose the dataset CRUD, taxonomy build, or service heartbeat routes
  under ``/api/datasets``; they must be absent from routing and OpenAPI (404).
- Generic mode (env unset or empty): all dataset-prefixed routes remain mounted
  for backward compatibility, but every HTTP operation under ``/api/datasets``
  is marked ``deprecated=True`` in OpenAPI.
"""

from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient

_HTTP_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
)


def _load_app(monkeypatch, tmp_path, mode: str | None):
    """Import a fresh FastAPI app bound to ``A2X_REGISTRY_MODE``."""
    monkeypatch.setenv("A2X_REGISTRY_HOME", str(tmp_path))
    if mode is None:
        monkeypatch.delenv("A2X_REGISTRY_MODE", raising=False)
    else:
        monkeypatch.setenv("A2X_REGISTRY_MODE", mode)
    for name in list(sys.modules):
        if name.startswith("a2x_registry"):
            monkeypatch.delitem(sys.modules, name, raising=False)
    from a2x_registry.backend.app import app
    return app


def test_appliance_mode_unmounts_dataset_prefixed_routes(monkeypatch, tmp_path):
    app = _load_app(monkeypatch, tmp_path, "appliance")
    paths = app.openapi()["paths"]

    assert not any(p.startswith("/api/datasets") for p in paths)
    # Image/instance and the common observability entry points stay mounted.
    for kept in ("/api/images", "/api/instances", "/api/warmup-status", "/api/search"):
        assert kept in paths

    client = TestClient(app)
    probes = [
        ("GET", "/api/datasets"),
        ("POST", "/api/datasets/ds/build"),
        ("POST", "/api/datasets/ds/services/svc/heartbeat"),
    ]
    for method, url in probes:
        resp = client.request(method, url, json={})
        assert resp.status_code == 404
        # Starlette's route-missing body (not a business-level 404).
        assert resp.json() == {"detail": "Not Found"}


@pytest.mark.parametrize("bad_mode", ["Appliance", "appliacne", "cluster"])
def test_app_import_rejects_invalid_mode(monkeypatch, tmp_path, bad_mode):
    """Direct uvicorn / launcher entry bypasses __main__ validation: must fail fast."""
    with pytest.raises(ValueError, match="A2X_REGISTRY_MODE"):
        _load_app(monkeypatch, tmp_path, bad_mode)


@pytest.mark.parametrize("mode", [None, ""])
def test_generic_mode_mounts_dataset_routes_as_deprecated(monkeypatch, tmp_path, mode):
    app = _load_app(monkeypatch, tmp_path, mode)
    paths = app.openapi()["paths"]

    dataset_paths = {
        p: item for p, item in paths.items() if p.startswith("/api/datasets")
    }
    assert "/api/datasets" in dataset_paths
    assert "/api/datasets/{dataset}/build" in dataset_paths
    assert "/api/datasets/{dataset}/services/{service_id}/heartbeat" in dataset_paths

    operations = [
        op
        for item in dataset_paths.values()
        for method, op in item.items()
        if method in _HTTP_METHODS
    ]
    assert len(operations) == 34
    assert all(op.get("deprecated") is True for op in operations)

    # Appliance-facing image/instance routes are never marked deprecated.
    for prefix in ("/api/images", "/api/instances"):
        image_ops = [
            op
            for p, item in paths.items()
            if p.startswith(prefix)
            for method, op in item.items()
            if method in _HTTP_METHODS
        ]
        assert image_ops
        assert all(not op.get("deprecated", False) for op in image_ops)
