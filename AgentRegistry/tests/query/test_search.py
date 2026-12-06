"""Query (search) feature tests.

Covers the A2X search surface:
- POST /api/search           — sync search; ``method="vector"`` gates on
                               ``[vector]`` extras (503 in lite). A2X /
                               Traditional methods are pure-LLM and run on
                               lite as long as ``llm_apikey.json`` exists.
- POST /api/search/judge     — relevance judge; pure-LLM, no extras gating.
                               Returns 503 with ``reason="llm_not_configured"``
                               when ``llm_apikey.json`` is absent.
- WS   /api/search/ws        — streaming search (lite delivers install hint
                               for vector method).

Each "503 in lite" assertion below is checking the *structured* error body
so SDK users see an actionable copy-pasteable hint, not a stack trace.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


def _register_generic(app, dataset):
    r = app.post(
        f"/api/datasets/{dataset}/services/generic",
        json={"name": "天气查询", "description": "查询城市天气和预报"},
    )
    assert r.status_code == 200, r.text


def _dataset_dir(dataset):
    """Resolve the on-disk dataset dir inside the lite fixture's home."""
    return Path(os.environ["A2X_REGISTRY_HOME"]) / "database" / dataset


def test_search_returns_503(lite_app, dataset):
    r = lite_app.post(
        "/api/search",
        json={"query": "x", "method": "vector", "dataset": dataset, "top_k": 3},
    )
    assert r.status_code == 503
    body = r.json()
    assert body["feature"] == "vector"
    assert body["extras"] == "vector"
    assert "pip install 'a2x-registry[vector]'" in body["detail"]


def test_search_judge_returns_503_when_llm_unconfigured(lite_app):
    """Judge is pure-LLM and un-gated from [vector], but it still needs
    ``llm_apikey.json``. In the lite test fixture the env var
    ``A2X_REGISTRY_HOME`` points at an empty tmp dir, so the LLM client
    raises ``LLMNotConfiguredError`` which the app handler renders as 503
    with ``reason: "llm_not_configured"`` + setup instructions in ``detail``.
    """
    r = lite_app.post(
        "/api/search/judge",
        json={"query": "x", "services": []},
    )
    assert r.status_code == 503
    body = r.json()
    assert body["reason"] == "llm_not_configured"
    assert "llm_apikey.json" in body["detail"]


def test_search_ws_returns_install_hint(lite_app, dataset):
    """WebSocket: server accepts, then sends an error JSON with the hint."""
    with lite_app.websocket_connect("/api/search/ws") as ws:
        ws.send_json({
            "query": "x", "method": "vector",
            "dataset": dataset, "top_k": 3,
        })
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert "pip install 'a2x-registry[vector]'" in msg["message"]


# ── A2X taxonomy precondition ────────────────────────────────────────────────
#
# Regression: an unbuilt taxonomy used to escape A2XSearch.__init__ as a
# FileNotFoundError → HTTP 500. It must be a 409 with a machine-readable
# reason and the build endpoint in ``detail`` instead.


def test_search_a2x_empty_dataset_returns_409(lite_app, dataset):
    """Dataset created but never built: A2X search is a client-precondition
    failure, not a server error. The dataset has no registry entry yet, so
    this covers the "not tracked by the registry" fallback."""
    r = lite_app.post(
        "/api/search",
        json={"query": "天气", "method": "a2x_get_all", "dataset": dataset},
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["reason"] == "taxonomy_not_built"
    assert body["dataset"] == dataset
    assert f"/api/datasets/{dataset}/build" in body["detail"]


@pytest.mark.parametrize("method", ["a2x_get_all", "a2x_get_one"])
def test_search_a2x_registered_without_taxonomy_returns_409(lite_app, dataset, method):
    """Registered service, no build: the registry resolves the state lazily
    (NONEXISTENT) instead of reporting the dataset as unmanaged."""
    _register_generic(lite_app, dataset)
    r = lite_app.post(
        "/api/search",
        json={"query": "天气", "method": method, "dataset": dataset},
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["reason"] == "taxonomy_not_built"
    assert f"/api/datasets/{dataset}/build" in body["detail"]


def test_search_a2x_unmanaged_dataset_missing_service_returns_409(lite_app):
    """An unmanaged dataset with a taxonomy but no service.json is just as
    unbuilt as one with no taxonomy: A2XSearch opens service.json too, so the
    precondition check must catch it instead of raising a 500."""
    name = "prebuilt_without_service"
    taxonomy_dir = _dataset_dir(name) / "taxonomy"
    taxonomy_dir.mkdir(parents=True)
    (taxonomy_dir / "taxonomy.json").write_text(
        json.dumps({"root": "root", "categories": {}}), encoding="utf-8"
    )
    (taxonomy_dir / "class.json").write_text(
        json.dumps({"categories": {}}), encoding="utf-8"
    )

    r = lite_app.post(
        "/api/search",
        json={"query": "天气", "method": "a2x_get_all", "dataset": name},
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["reason"] == "taxonomy_not_built"
    assert body["dataset"] == name


def test_search_service_invalidate_dataset_drops_only_its_instances():
    """A rebuild must drop the dataset's cached A2X instances (keyed by
    ``{dataset}_{mode}``) without touching other datasets."""
    from a2x_registry.backend.services.search_service import SearchService

    svc = SearchService()
    svc._a2x_instances.update({
        "ds1_a2x_get_all": object(),
        "ds1_a2x_get_one": object(),
        "ds10_a2x_get_all": object(),
        "ds2_a2x_get_all": object(),
    })

    svc.invalidate_dataset("ds1")

    assert set(svc._a2x_instances) == {"ds10_a2x_get_all", "ds2_a2x_get_all"}


def test_search_a2x_outdated_taxonomy_returns_409(lite_app, dataset):
    """A tree built before the service list changed is rejected with a
    distinct ``taxonomy_outdated`` reason and a rebuild hint."""
    _register_generic(lite_app, dataset)
    taxonomy_dir = _dataset_dir(dataset) / "taxonomy"
    taxonomy_dir.mkdir(parents=True)
    (taxonomy_dir / "taxonomy.json").write_text(
        json.dumps({"root": "root", "categories": {}}), encoding="utf-8"
    )
    (taxonomy_dir / "class.json").write_text(
        json.dumps({"categories": {}}), encoding="utf-8"
    )
    # Deliberately does not match _compute_build_hash of the registered service.
    (taxonomy_dir / "build_config.json").write_text(
        json.dumps({"service_hash": "stale-hash"}), encoding="utf-8"
    )

    r = lite_app.post(
        "/api/search",
        json={"query": "天气", "method": "a2x_get_all", "dataset": dataset},
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["reason"] == "taxonomy_outdated"
    assert f"/api/datasets/{dataset}/build" in body["detail"]


def test_search_ws_a2x_reports_taxonomy_not_built(lite_app, dataset):
    """WebSocket path shares the same check: the error message must point at
    the build endpoint instead of leaking a FileNotFoundError."""
    with lite_app.websocket_connect("/api/search/ws") as ws:
        ws.send_json({
            "query": "天气", "method": "a2x_get_all", "dataset": dataset,
        })
        msg = ws.receive_json()
    assert msg["type"] == "error"
    assert "尚未构建分类树" in msg["message"]
    assert f"/api/datasets/{dataset}/build" in msg["message"]


def test_search_route_passes_gate_full(full_app):
    """In full mode the search gate is a no-op and the route is mounted."""
    from a2x_registry.common import feature_flags
    feature_flags.require("vector")  # must not raise in full mode

    paths = [r.path for r in full_app.app.routes if hasattr(r, "path")]
    assert "/api/search" in paths
    assert "/api/search/judge" in paths
