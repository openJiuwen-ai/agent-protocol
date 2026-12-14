"""Query (build) feature tests.

The taxonomy-build endpoint is part of the query feature because A2X
search depends on a built taxonomy. Build behavior:

- POST /api/datasets/{ds}/build         — available on lite: build is a
                                          pure-LLM workflow; only needs
                                          ``llm_apikey.json``. The actual
                                          build runs in a background task;
                                          the trigger returns 200 immediately.
- GET  /api/datasets/{ds}/build/status  — light: works in both modes
"""

from __future__ import annotations


def test_build_trigger_works_in_lite(lite_app, dataset):
    """Build trigger returns 200 in lite mode — the route was un-gated when
    A2X build became pure-LLM. The async background task may still fail if
    ``llm_apikey.json`` is missing, but that's out of band from this response.
    """
    r = lite_app.post(
        f"/api/datasets/{dataset}/build", json={"resume": "no"}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["dataset"] == dataset
    assert body["status"] == "started"


def test_build_status_works_in_lite(lite_app, dataset):
    """Build status reads ``_build_jobs`` dict; no extras needed."""
    r = lite_app.get(f"/api/datasets/{dataset}/build/status")
    assert r.status_code == 200
    assert r.json()["status"] == "idle"


def test_build_status_route_full(full_app):
    full_app.post("/api/datasets", json={"name": "full_status"})
    r = full_app.get("/api/datasets/full_status/build/status")
    assert r.status_code == 200
    assert r.json()["status"] == "idle"


def test_build_success_invalidates_cached_a2x(lite_app, dataset, monkeypatch):
    """After a successful build, A2X instances holding the pre-build tree must
    be dropped so the next search does not serve the old taxonomy."""
    import threading

    from a2x_registry.backend.routers import build as build_router
    from a2x_registry.backend.services.search_service import search_service

    r = lite_app.post(
        f"/api/datasets/{dataset}/services/generic",
        json={"name": "天气查询", "description": "查询城市天气和预报"},
    )
    assert r.status_code == 200, r.text

    stale_key = f"{dataset}_get_all"
    prefix_sibling_key = f"{dataset}_extra_get_all"
    search_service._a2x_instances[stale_key] = object()
    search_service._a2x_instances[prefix_sibling_key] = object()
    try:
        class _FakeBuilder:
            def __init__(self, *args, **kwargs):
                pass

            def build(self, resume=None):
                return None

        monkeypatch.setattr(
            "a2x_registry.a2x.build.taxonomy_builder.TaxonomyBuilder",
            _FakeBuilder,
        )
        build_router._build_jobs[dataset] = {
            "status": "running",
            "message": "Building, please wait...",
            "started_at": 0.0,
            "finished_at": None,
            "logs": [],
        }

        build_router._run_taxonomy_build(dataset, "no", {}, threading.Event())

        assert stale_key not in search_service._a2x_instances
        assert prefix_sibling_key in search_service._a2x_instances
        assert build_router._build_jobs[dataset]["status"] == "done"
    finally:
        search_service._a2x_instances.pop(stale_key, None)
        search_service._a2x_instances.pop(prefix_sibling_key, None)
