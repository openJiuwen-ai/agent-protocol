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
