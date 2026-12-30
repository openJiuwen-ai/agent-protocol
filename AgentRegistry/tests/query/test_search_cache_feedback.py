"""Search response cache, invalidation, and feedback endpoint tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace


class _FakeSearcher:
    def __init__(self):
        self.calls = 0

    def search(self, query, top_k=None):
        self.calls += 1
        result = SimpleNamespace(
            id=f"svc-{self.calls}",
            name=f"service-{self.calls}",
            description=f"query={query}",
        )
        stats = SimpleNamespace(llm_calls=1, total_tokens=7)
        return [result], stats


def _service_with_fake(monkeypatch):
    from a2x_registry.backend.services.search_service import SearchService

    monkeypatch.setenv("A2X_REGISTRY_SEARCH_CACHE_TTL_SECONDS", "60")
    svc = SearchService()
    fake = _FakeSearcher()
    monkeypatch.setattr(svc, "_get_traditional", lambda dataset: fake)
    return svc, fake


def test_search_cache_hit_and_bypass(monkeypatch):
    svc, fake = _service_with_fake(monkeypatch)
    first = svc.search("weather", "traditional", dataset="ds1")
    second = svc.search("weather", "traditional", dataset="ds1")
    third = svc.search("weather", "traditional", dataset="ds1", use_cache=False)

    assert fake.calls == 2
    assert first["stats"]["cache_hit"] is False
    assert second["stats"]["cache_hit"] is True
    assert second["results"] == first["results"]
    assert third["stats"]["cache_hit"] is False
    assert third["results"][0]["id"] == "svc-2"


def test_search_cache_key_isolates_query_method_dataset_and_provider(monkeypatch):
    svc, fake = _service_with_fake(monkeypatch)
    vector_fake = _FakeSearcher()
    monkeypatch.setattr(svc, "_get_vector", lambda dataset: vector_fake)
    svc.search("weather", "traditional", dataset="ds1", top_k=5)
    svc.search("weather", "traditional", dataset="ds1", top_k=10)
    svc.search("news", "traditional", dataset="ds1", top_k=5)
    svc.search("weather", "traditional", dataset="ds2", top_k=5)
    assert fake.calls == 4

    svc.search("weather", "vector", dataset="ds2", top_k=5)
    svc.search("weather", "vector", dataset="ds2", top_k=5)
    assert vector_fake.calls == 1

    svc.switch_provider("other-provider")
    svc.search("weather", "traditional", dataset="ds1", top_k=5)
    assert fake.calls == 5


def test_search_cache_expires_and_invalidates_per_dataset(monkeypatch):
    svc, fake = _service_with_fake(monkeypatch)
    svc.search("weather", "traditional", dataset="ds1")
    svc.search("weather", "traditional", dataset="ds2")
    assert fake.calls == 2

    svc.invalidate_dataset("ds1")
    svc.search("weather", "traditional", dataset="ds1")
    svc.search("weather", "traditional", dataset="ds2")
    assert fake.calls == 3

    for key in list(svc._search_cache):
        _, value = svc._search_cache[key]
        svc._search_cache[key] = (0.0, value)
    svc.search("weather", "traditional", dataset="ds2")
    assert fake.calls == 4


def test_search_cache_disabled_when_ttl_zero(monkeypatch):
    monkeypatch.setenv("A2X_REGISTRY_SEARCH_CACHE_TTL_SECONDS", "0")
    from a2x_registry.backend.services.search_service import SearchService

    svc = SearchService()
    fake = _FakeSearcher()
    monkeypatch.setattr(svc, "_get_traditional", lambda dataset: fake)
    svc.search("weather", "traditional", dataset="ds1")
    svc.search("weather", "traditional", dataset="ds1")
    assert fake.calls == 2


def test_search_feedback_endpoint_appends_validated_jsonl(lite_app, dataset):
    comment = "x" * 5000
    r = lite_app.post(
        "/api/search/feedback",
        json={
            "query": " 天气 ",
            "dataset": dataset,
            "method": "a2x_get_all",
            "top_k": 5,
            "selected_service_ids": ["svc-1"],
            "relevant_service_ids": ["svc-1", "svc-2"],
            "failed": False,
            "comment": comment,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "recorded"

    path = Path(os.environ["A2X_REGISTRY_HOME"]) / "database" / "feedback" / "search_feedback.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["query"] == "天气"
    assert record["dataset"] == dataset
    assert record["method"] == "a2x_get_all"
    assert record["top_k"] == 5
    assert record["selected_service_ids"] == ["svc-1"]
    assert record["relevant_service_ids"] == ["svc-1", "svc-2"]
    assert record["failed"] is False
    assert len(record["comment"]) == 4000
    assert record["ts"].endswith("Z")


def test_search_feedback_endpoint_rejects_invalid_input(lite_app, dataset):
    for payload in (
        {"query": "  ", "dataset": dataset},
        {"query": "weather", "dataset": "  "},
        {"query": "weather", "dataset": dataset, "top_k": 0},
    ):
        r = lite_app.post("/api/search/feedback", json=payload)
        assert r.status_code == 422, r.text


def test_cache_generation_prevents_stale_write_after_invalidation(monkeypatch):
    from a2x_registry.backend.services.search_service import SearchService

    monkeypatch.setenv("A2X_REGISTRY_SEARCH_CACHE_TTL_SECONDS", "60")
    svc = SearchService()

    class _InvalidatingSearcher(_FakeSearcher):
        def search(self, query, top_k=None):
            result = super().search(query, top_k=top_k)
            svc.invalidate_dataset("ds1")
            return result

    fake = _InvalidatingSearcher()
    monkeypatch.setattr(svc, "_get_traditional", lambda dataset: fake)
    svc.search("weather", "traditional", dataset="ds1")
    assert svc._search_cache == {}
    svc.search("weather", "traditional", dataset="ds1")
    assert fake.calls == 2


def test_purge_dataset_and_reset_a2x_clear_response_cache(monkeypatch):
    svc, fake = _service_with_fake(monkeypatch)
    monkeypatch.setattr("a2x_registry.backend.services.search_service.feature_flags.has", lambda feature: False)
    svc.search("weather", "traditional", dataset="ds1")
    svc.search("weather", "traditional", dataset="ds2")
    svc.purge_dataset("ds1")
    assert all(key[0] != "ds1" for key in svc._search_cache)
    assert any(key[0] == "ds2" for key in svc._search_cache)
    svc.reset_a2x()
    assert svc._search_cache == {}
    svc.search("weather", "traditional", dataset="ds2")
    assert fake.calls == 3


def test_cache_ttl_rejects_non_finite_config(monkeypatch):
    from a2x_registry.backend.services.search_service import SearchService

    monkeypatch.setenv("A2X_REGISTRY_SEARCH_CACHE_TTL_SECONDS", "nan")
    svc = SearchService()
    assert svc._search_cache_ttl_seconds == 60.0
