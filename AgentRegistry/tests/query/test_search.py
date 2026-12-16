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
    """A rebuild must drop this dataset's cached A2X instances (keyed by
    ``{dataset}_{mode}``) without touching other datasets, including ones
    whose name starts with this dataset name plus an underscore."""
    from a2x_registry.a2x.search.a2x_search import VALID_MODES
    from a2x_registry.backend.services.search_service import SearchService

    svc = SearchService()
    svc._a2x_instances.update({f"ds1_{mode}": object() for mode in VALID_MODES})
    svc._a2x_instances.update({
        f"ds1_extra_{mode}": object() for mode in VALID_MODES
    })
    svc._a2x_instances["ds10_get_all"] = object()
    svc._a2x_instances["ds2_get_all"] = object()

    svc.invalidate_dataset("ds1")

    assert set(svc._a2x_instances) == {
        *(f"ds1_extra_{mode}" for mode in VALID_MODES),
        "ds10_get_all",
        "ds2_get_all",
    }


def test_invalidate_dataset_keeps_datasets_named_with_its_prefix():
    """``alpha`` is a prefix of ``alpha_beta``, which is a prefix of
    ``alpha_beta_gamma``; rebuilding ``alpha`` must drop only alpha's own
    ``{dataset}_{mode}`` keys, not the other two datasets' caches."""
    from a2x_registry.a2x.search.a2x_search import VALID_MODES
    from a2x_registry.backend.services.search_service import SearchService

    svc = SearchService()
    for dataset in ("alpha", "alpha_beta", "alpha_beta_gamma"):
        for mode in VALID_MODES:
            svc._a2x_instances[f"{dataset}_{mode}"] = object()

    svc.invalidate_dataset("alpha")

    assert set(svc._a2x_instances) == {
        f"{dataset}_{mode}"
        for dataset in ("alpha_beta", "alpha_beta_gamma")
        for mode in VALID_MODES
    }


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


def test_search_a2x_external_build_is_picked_up_without_restart(lite_app, dataset):
    """A build run outside the API (``a2x-build`` CLI or another tool) writes
    the tree without calling ``refresh_taxonomy_state``. The next search must
    see those files instead of serving a cached NONEXISTENT until restart."""
    from a2x_registry.backend.services import search_service as search_service_module
    from a2x_registry.common.errors import TaxonomyUnavailableError
    from a2x_registry.register.service import _compute_build_hash

    _register_generic(lite_app, dataset)

    with pytest.raises(TaxonomyUnavailableError) as exc_info:
        search_service_module._check_taxonomy(dataset)
    assert exc_info.value.reason == "not_built"

    # Simulate the external builder: files appear on disk, no API call.
    service_path = _dataset_dir(dataset) / "service.json"
    services = json.loads(service_path.read_text(encoding="utf-8"))
    taxonomy_dir = _dataset_dir(dataset) / "taxonomy"
    taxonomy_dir.mkdir()
    (taxonomy_dir / "taxonomy.json").write_text(
        json.dumps({"root": "root", "categories": {}}), encoding="utf-8")
    (taxonomy_dir / "class.json").write_text(
        json.dumps({"categories": {}}), encoding="utf-8")
    (taxonomy_dir / "build_config.json").write_text(
        json.dumps({"service_hash": _compute_build_hash(services)}),
        encoding="utf-8",
    )

    # Must not raise: the gate now accepts the externally built tree.
    search_service_module._check_taxonomy(dataset)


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


def test_purge_dataset_drops_only_its_own_a2x_instances(monkeypatch):
    """Deleting ``beta`` must drop only beta's own cached instances.

    ``beta_extra`` and ``beta_extra_deep`` are separate datasets whose keys
    start with the same string prefix; a purge by string prefix would wipe
    their A2X caches too. The vector probe is forced on so the Chroma branch
    is exercised; with chromadb absent it degrades to a logged warning.
    """
    from a2x_registry.a2x.search.a2x_search import VALID_MODES
    from a2x_registry.backend.services import search_service

    monkeypatch.setattr(
        search_service.feature_flags, "has", lambda feature: True
    )

    svc = search_service.SearchService()
    for dataset in ("beta", "beta_extra", "beta_extra_deep"):
        for mode in VALID_MODES:
            svc._a2x_instances[f"{dataset}_{mode}"] = object()
        svc._vector_instances[dataset] = object()
        svc._traditional_instances[dataset] = object()
    svc._a2x_instances["beta2_get_all"] = object()

    svc.purge_dataset("beta")

    assert set(svc._a2x_instances) == {
        *(f"{dataset}_{mode}"
          for dataset in ("beta_extra", "beta_extra_deep")
          for mode in VALID_MODES),
        "beta2_get_all",
    }
    assert set(svc._vector_instances) == {"beta_extra", "beta_extra_deep"}
    assert set(svc._traditional_instances) == {
        "beta_extra", "beta_extra_deep",
    }


def test_purge_dataset_drops_caches_in_lite_install(monkeypatch, caplog):
    """Lite installs have no Chroma index, but A2X and Traditional are
    pure-LLM engines and cache in lite too; deleting a dataset must still
    drop them. The vector probe is forced off, so the Chroma branch is
    skipped and no Chroma import or warning should happen.
    """
    import logging

    from a2x_registry.a2x.search.a2x_search import VALID_MODES
    from a2x_registry.backend.services import search_service

    monkeypatch.setattr(
        search_service.feature_flags, "has", lambda feature: False
    )

    svc = search_service.SearchService()
    for dataset in ("beta", "beta_extra"):
        for mode in VALID_MODES:
            svc._a2x_instances[f"{dataset}_{mode}"] = object()
        svc._vector_instances[dataset] = object()
        svc._traditional_instances[dataset] = object()

    with caplog.at_level(logging.WARNING):
        svc.purge_dataset("beta")

    assert set(svc._a2x_instances) == {
        f"beta_extra_{mode}" for mode in VALID_MODES
    }
    assert set(svc._vector_instances) == {"beta_extra"}
    assert set(svc._traditional_instances) == {"beta_extra"}
    assert not [
        r for r in caplog.records if "Failed to clear ChromaDB" in r.getMessage()
    ]
