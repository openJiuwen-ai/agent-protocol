"""Unified search service — facade over A2X, Vector, and Traditional search."""

import copy
import json
import math
import os
import threading
import time
import logging
from pathlib import Path
from typing import Dict, Generator, List, Optional

from a2x_registry.common import feature_flags
from a2x_registry.common.errors import TaxonomyUnavailableError

logger = logging.getLogger(__name__)

# Concurrency of A2X's recursive LLM navigation. Bounded by the LLM
# provider's rate limit more than by local CPU — tune per deployment.
_DEFAULT_LLM_WORKERS = 20
try:
    _LLM_WORKERS = int(os.environ.get("A2X_REGISTRY_LLM_WORKERS", "") or _DEFAULT_LLM_WORKERS)
except ValueError:
    logger.warning("ignoring invalid A2X_REGISTRY_LLM_WORKERS (using %s)", _DEFAULT_LLM_WORKERS)
    _LLM_WORKERS = _DEFAULT_LLM_WORKERS

_DEFAULT_SEARCH_CACHE_TTL_SECONDS = 60.0
_DEFAULT_SEARCH_CACHE_MAX_ENTRIES = 256
_MAX_FEEDBACK_COMMENT_CHARS = 4000
_MAX_FEEDBACK_ID_ITEMS = 200


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("ignoring invalid %s (using %s)", name, default)
        return default
    if not math.isfinite(value) or value < 0:
        logger.warning("ignoring invalid %s (using %s)", name, default)
        return default
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("ignoring invalid %s (using %s)", name, default)
        return default
    if value <= 0:
        logger.warning("ignoring non-positive %s (using %s)", name, default)
        return default
    return value

# Optional reference to RegistryService for taxonomy state checks.
# Set via set_registry() during app startup.
_registry = None


def set_registry(registry) -> None:
    """Bind the RegistryService so A2X searches can check taxonomy state."""
    global _registry
    _registry = registry


def _check_taxonomy(dataset: str) -> None:
    """Raise TaxonomyUnavailableError if the taxonomy cannot serve this search.

    Only checked for registry-managed datasets (those _registry knows about).
    Unmanaged datasets (e.g. ToolRet_clean pre-built) are always allowed
    through as long as the files A2XSearch will open are present — a missing
    tree must surface as "build first", not as an unhandled
    ``FileNotFoundError`` (HTTP 500) from ``A2XSearch.__init__``.
    """
    if _registry is None:
        return
    from a2x_registry.register.models import TaxonomyState
    state = _registry.check_taxonomy_state(dataset)
    if state is None:
        # Not tracked by this registry instance. A2XSearch still opens these
        # files unconditionally (taxonomy.json, class.json and service.json),
        # so check all three here instead of letting the open() failure escape
        # as a 500.
        if not (_registry.taxonomy_path(dataset).is_file()
                and _registry.class_path(dataset).is_file()
                and _registry.service_json_path(dataset).is_file()):
            raise TaxonomyUnavailableError(
                dataset,
                "not_built",
                f"Dataset '{dataset}' 尚未构建分类树，"
                f"请先调用 POST /api/datasets/{dataset}/build 构建后再搜索",
            )
        return
    if state == TaxonomyState.UNAVAILABLE:
        raise TaxonomyUnavailableError(
            dataset,
            "outdated",
            f"Dataset '{dataset}' 的分类树已过时（services 已变更），"
            f"请重新调用 POST /api/datasets/{dataset}/build 后再搜索",
        )
    if state == TaxonomyState.NONEXISTENT:
        raise TaxonomyUnavailableError(
            dataset,
            "not_built",
            f"Dataset '{dataset}' 尚未构建分类树，"
            f"请先调用 POST /api/datasets/{dataset}/build 构建后再搜索",
        )


def _require_registry():
    """Resolve the bound registry or fail loudly (these path-resolving
    helpers are useless without it)."""
    if _registry is None:
        raise RuntimeError(
            "SearchService called before set_registry(); call init_registry_service "
            "in the dataset router and search_service.set_registry on startup."
        )
    return _registry


def discover_datasets() -> List[str]:
    """Return names of all datasets that have both service.json and query.json."""
    reg = _require_registry()
    return [
        info["name"] for info in reg.list_datasets_with_counts()
        if reg.query_path(info["name"]).exists()
    ]


def resolve_dataset_paths(dataset: str) -> Dict[str, Path]:
    """Resolve file paths for a given dataset name."""
    reg = _require_registry()
    return {
        "service_path": reg.service_json_path(dataset),
        "query_path": reg.query_path(dataset),
        "taxonomy_path": reg.taxonomy_path(dataset),
        "class_path": reg.class_path(dataset),
    }


class SearchService:
    """Manages search engine instances and provides a unified search interface.

    Thread-safe: all instance caches are protected by a single RLock.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._a2x_instances: Dict[str, object] = {}
        self._vector_instances: Dict[str, object] = {}
        self._traditional_instances: Dict[str, object] = {}
        self._embedding_models: Dict[str, object] = {}  # keyed by model name
        self._llm_client = None        # Shared LLM client for judge/other non-search calls
        self._current_provider: str = ""
        self._cache_lock = threading.RLock()
        self._cache_generation = 0
        self._search_cache: Dict[tuple, tuple[float, Dict]] = {}
        self._search_cache_ttl_seconds = _env_float(
            "A2X_REGISTRY_SEARCH_CACHE_TTL_SECONDS", _DEFAULT_SEARCH_CACHE_TTL_SECONDS
        )
        self._search_cache_max_entries = _env_int(
            "A2X_REGISTRY_SEARCH_CACHE_MAX_ENTRIES", _DEFAULT_SEARCH_CACHE_MAX_ENTRIES
        )
        self._feedback_lock = threading.Lock()

    # ── Provider management ──────────────────────────────────────────────────

    def get_current_provider(self) -> str:
        return self._current_provider

    def switch_provider(self, name: str) -> None:
        """Switch the active LLM provider and reset all A2X engine instances."""
        self.reset_a2x()
        self._current_provider = name

    # ── Engine accessors (lazy-load, cached) ─────────────────────────────────

    @staticmethod
    def read_vector_config(dataset: str) -> str:
        """Read the embedding-model name for a dataset (default if missing)."""
        return _require_registry().get_vector_config(dataset)["embedding_model"]

    def _get_embedding_model(self, model_name: str | None = None):
        """Get or create an EmbeddingModel by name (cached by model name)."""
        from a2x_registry.vector.utils.embedding_constants import DEFAULT_EMBEDDING_MODEL
        name = model_name or DEFAULT_EMBEDDING_MODEL
        with self._lock:
            if name not in self._embedding_models:
                from a2x_registry.vector.utils.embedding import EmbeddingModel
                self._embedding_models[name] = EmbeddingModel(name)
            return self._embedding_models[name]

    def get_embedding_model_for_dataset(self, dataset: str):
        """Resolve the dataset's configured embedding model and return the instance."""
        return self._get_embedding_model(self.read_vector_config(dataset))

    def _get_llm_client(self):
        with self._lock:
            if self._llm_client is None:
                from a2x_registry.common.llm_client import LLMClient
                self._llm_client = LLMClient()
            return self._llm_client

    def _get_a2x(self, dataset: str, mode: str):
        # A2X is pure LLM (no embeddings); runs on the lite install.
        key = f"{dataset}_{mode}"
        with self._lock:
            if key not in self._a2x_instances:
                from a2x_registry.a2x.search.a2x_search import A2XSearch
                paths = resolve_dataset_paths(dataset)
                self._a2x_instances[key] = A2XSearch(
                    taxonomy_path=str(paths["taxonomy_path"]),
                    class_path=str(paths["class_path"]),
                    service_path=str(paths["service_path"]),
                    max_workers=_LLM_WORKERS,
                    parallel=True,
                    mode=mode,
                )
            return self._a2x_instances[key]

    def _get_traditional(self, dataset: str):
        # Traditional (MCP-style full-context) is pure LLM; runs on lite.
        with self._lock:
            if dataset not in self._traditional_instances:
                from a2x_registry.traditional.search.traditional_search import TraditionalSearch
                paths = resolve_dataset_paths(dataset)
                self._traditional_instances[dataset] = TraditionalSearch(
                    service_path=str(paths["service_path"]),
                )
            return self._traditional_instances[dataset]

    def _get_vector(self, dataset: str):
        feature_flags.require("vector")
        with self._lock:
            if dataset not in self._vector_instances:
                from a2x_registry.vector.search.vector_search import VectorSearch
                paths = resolve_dataset_paths(dataset)
                collection = dataset.lower().replace("-", "_")
                model_name = self.read_vector_config(dataset)
                self._vector_instances[dataset] = VectorSearch(
                    service_path=str(paths["service_path"]),
                    collection_name=collection,
                    model_name=model_name,
                    model=self._get_embedding_model(model_name),
                )
            return self._vector_instances[dataset]

    def reset_a2x(self) -> None:
        """Clear all A2X and LLM instances (e.g. after provider switch)."""
        with self._lock:
            self._a2x_instances.clear()
            self._llm_client = None
        self._invalidate_search_cache()

    def _invalidate_search_cache(self, dataset: str | None = None) -> None:
        with self._cache_lock:
            self._cache_generation += 1
            if dataset is None:
                self._search_cache.clear()
                return
            stale = [key for key in self._search_cache if key[0] == dataset]
            for key in stale:
                self._search_cache.pop(key, None)

    def _cache_generation_now(self) -> int:
        with self._cache_lock:
            return self._cache_generation

    def _cache_get(self, key: tuple) -> Dict | None:
        if self._search_cache_ttl_seconds <= 0:
            return None
        with self._cache_lock:
            entry = self._search_cache.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if time.monotonic() >= expires_at:
                self._search_cache.pop(key, None)
                return None
        return copy.deepcopy(value)

    def _cache_put(self, key: tuple, value: Dict, generation: int) -> None:
        if self._search_cache_ttl_seconds <= 0:
            return
        with self._cache_lock:
            if generation != self._cache_generation:
                return
            if key not in self._search_cache and len(self._search_cache) >= self._search_cache_max_entries:
                oldest = next(iter(self._search_cache))
                self._search_cache.pop(oldest, None)
            expires_at = time.monotonic() + self._search_cache_ttl_seconds
            self._search_cache[key] = (expires_at, copy.deepcopy(value))

    def invalidate_dataset(self, dataset: str) -> None:
        """Drop cached A2X instances for one dataset (e.g. after a rebuild).

        A2X instances are keyed ``f"{dataset}_{mode}"`` and load the taxonomy
        tree at construction time, so a successful build must invalidate them
        or the next search silently serves the old tree. Dataset names may
        contain underscores and may be a prefix of another dataset name
        (``alpha`` vs ``alpha_beta``), so drop the exact ``{dataset}_{mode}``
        keys of this dataset's modes rather than every key with the string
        prefix ``{dataset}_``; other datasets (and the shared LLM client)
        stay.
        """
        from a2x_registry.a2x.search.a2x_search import VALID_MODES
        with self._lock:
            for mode in VALID_MODES:
                self._a2x_instances.pop(f"{dataset}_{mode}", None)
        self._invalidate_search_cache(dataset)

    def purge_dataset(self, dataset: str) -> None:
        """Drop all search-side state for a dataset (cached instances + Chroma).

        Called from the dataset-delete endpoint so the router doesn't have
        to know about ChromaDB internals or the cache dict layout.
        Best-effort: ChromaDB clear failures are logged but not raised
        (the caller is mid-delete and shouldn't be blocked by side state).

        The cached instances are dropped in every install mode: A2X and
        Traditional are pure-LLM engines and cache in lite installs too, so a
        deleted dataset must not stay reachable through them. Only the
        ChromaDB clear is gated on ``[vector]``; a lite install has no vector
        index, and the best-effort ``try/except`` below only logs a warning
        if the import or clear fails.

        A2X instances are keyed ``f"{dataset}_{mode}"``; dataset names may
        contain underscores and may be a prefix of another dataset name
        (``beta`` vs ``beta_extra``), so drop this dataset's exact
        ``{dataset}_{mode}`` keys instead of every key sharing the string
        prefix ``{dataset}_``.
        """
        if feature_flags.has("vector"):
            # Clear ChromaDB collection (idempotent — collection may not exist)
            try:
                from a2x_registry.vector.utils.chroma_store import ChromaStore
                collection = dataset.lower().replace("-", "_")
                chroma_dir = str(_require_registry().chroma_dir())
                ChromaStore(collection, chroma_dir).clear()
                logger.info("Cleared ChromaDB collection: %s", collection)
            except Exception as e:
                logger.warning("Failed to clear ChromaDB for %s: %s", dataset, e)

        # Drop cached search instances (vector / a2x variants / traditional)
        from a2x_registry.a2x.search.a2x_search import VALID_MODES
        with self._lock:
            self._vector_instances.pop(dataset, None)
            for mode in VALID_MODES:
                self._a2x_instances.pop(f"{dataset}_{mode}", None)
            self._traditional_instances.pop(dataset, None)
        self._invalidate_search_cache(dataset)

    # ── Vector sync ──────────────────────────────────────────────────────────

    def sync_vector(self, dataset: str) -> None:
        """Incrementally sync the ChromaDB index with current service.json.

        Only re-encodes services whose description changed or are new.
        Removes IDs no longer in service.json.
        If the configured embedding model differs from the stored one, does a full rebuild.
        Invalidates the cached VectorSearch instance if anything changed.
        """
        paths = resolve_dataset_paths(dataset)
        service_path = paths["service_path"]
        if not service_path.exists():
            logger.warning("sync_vector: service.json not found for %s", dataset)
            return

        with open(service_path, encoding="utf-8") as f:
            services = json.load(f)

        target = {s["id"]: s.get("description", "") for s in services}
        if not target:
            logger.info("sync_vector: no services in %s, skipping", dataset)
            return

        model_name = self.read_vector_config(dataset)

        from a2x_registry.vector.utils.chroma_store import ChromaStore
        collection = dataset.lower().replace("-", "_")
        chroma_dir = str(_require_registry().chroma_dir())
        store = ChromaStore(collection, chroma_dir, embedding_model=model_name)

        # Detect embedding model mismatch → full rebuild
        stored_model = store.stored_embedding_model
        full_rebuild = stored_model is not None and stored_model != model_name
        if full_rebuild:
            logger.info("sync_vector: model changed %s → %s for %s, full rebuild",
                        stored_model, model_name, dataset)
            store.clear()
            # Recreate collection with updated metadata
            store = ChromaStore(collection, chroma_dir, embedding_model=model_name)

        existing = store.get_all_docs()  # {id: text}
        to_delete = [id_ for id_ in existing if id_ not in target]
        to_upsert = {id_: desc for id_, desc in target.items()
                     if id_ not in existing or existing[id_] != desc}

        if not to_delete and not to_upsert:
            logger.info("sync_vector: %s already up-to-date (%d docs)", dataset, len(target))
            return

        if to_delete:
            store.delete_ids(to_delete)
            logger.info("sync_vector: deleted %d docs from %s", len(to_delete), dataset)

        if to_upsert:
            model = self._get_embedding_model(model_name)
            ids = list(to_upsert.keys())
            texts = list(to_upsert.values())
            embeddings = model.encode(texts, show_progress=False).tolist()
            store.upsert(ids=ids, texts=texts, embeddings=embeddings)
            logger.info("sync_vector: upserted %d docs in %s", len(to_upsert), dataset)

        # Invalidate cached VectorSearch — it holds a stale service list
        with self._lock:
            self._vector_instances.pop(dataset, None)
        self._invalidate_search_cache(dataset)

    def schedule_vector_sync(self, dataset: str) -> None:
        """Launch a background daemon thread to sync the vector index.

        Lite-safe: returns early without spawning a thread when ``[vector]``
        is not installed (the on_service_changed callback registered in
        startup.py is also skipped in that case, but this guard is a
        defense in depth).
        """
        if not feature_flags.has("vector"):
            return
        t = threading.Thread(target=self._sync_vector_safe, args=(dataset,), daemon=True)
        t.start()

    def _sync_vector_safe(self, dataset: str) -> None:
        try:
            self.sync_vector(dataset)
        except Exception as e:
            logger.error("sync_vector failed for %s: %s", dataset, e, exc_info=True)

    # ── Search ───────────────────────────────────────────────────────────────

    def judge_services(self, query: str, services: list) -> list:
        """Use shared LLM to judge service relevance. Returns list of {service_id, relevant}."""
        llm = self._get_llm_client()

        svc_list = "\n".join(
            f"{i+1}. {s.name}: {s.description[:200]}"
            for i, s in enumerate(services)
        )
        prompt = (
            f"Given the user query, judge which services are relevant "
            f"(can help fulfill any part of the query) and which are irrelevant.\n\n"
            f"Query: {query}\n\nServices:\n{svc_list}\n\n"
            f'Return ONLY the numbers of RELEVANT services, separated by commas '
            f'(e.g. "1,3,5"). Return "NONE" if no service is relevant.'
        )

        resp = llm.call([{"role": "user", "content": prompt}], temperature=0.0, max_tokens=200)

        relevant_ids = set()
        if resp.content.strip().upper() != "NONE":
            for part in resp.content.replace(",", " ").split():
                try:
                    num = int(part.strip())
                    if 1 <= num <= len(services):
                        relevant_ids.add(services[num - 1].id)
                except ValueError:
                    continue

        return [
            {"service_id": s.id, "relevant": s.id in relevant_ids}
            for s in services
        ]

    def search(self, query: str, method: str, dataset: str = "ToolRet_clean",
               top_k: int = 10, use_cache: bool = True) -> Dict:
        """Execute search and return unified response dict (no streaming)."""
        start = time.time()
        if method.startswith("a2x"):
            _check_taxonomy(dataset)
        cache_key = (dataset, method, query, top_k, self._current_provider)
        generation = self._cache_generation_now()
        if use_cache:
            cached = self._cache_get(cache_key)
            if cached is not None:
                cached.setdefault("stats", {})["cache_hit"] = True
                cached["elapsed_time"] = round(time.time() - start, 2)
                return cached

        if method.startswith("a2x"):
            mode = method.replace("a2x_", "")
            results, stats = self._get_a2x(dataset, mode).search(query)
            stats_dict = {
                "llm_calls": stats.llm_calls,
                "total_tokens": stats.total_tokens,
                "visited_categories": len(stats.visited_categories),
                "pruned_categories": len(stats.pruned_categories),
            }
        elif method == "vector":
            results, stats = self._get_vector(dataset).search(query, top_k=top_k)
            stats_dict = {"llm_calls": 0, "total_tokens": 0}
        elif method == "traditional":
            results, stats = self._get_traditional(dataset).search(query)
            stats_dict = {"llm_calls": stats.llm_calls, "total_tokens": stats.total_tokens}
        else:
            raise ValueError(f"Unknown method: {method}")

        result = {
            "results": [{"id": r.id, "name": r.name, "description": r.description}
                        for r in results],
            "stats": {**stats_dict, "cache_hit": False},
            "elapsed_time": round(time.time() - start, 2),
        }
        if use_cache:
            self._cache_put(cache_key, result, generation)
        return result

    def record_feedback(self, payload: Dict) -> Dict:
        """Append one search quality feedback record to the registry feedback JSONL."""
        query = str(payload.get("query") or "").strip()
        dataset = str(payload.get("dataset") or "").strip()
        if not query:
            raise ValueError("query must be a non-empty string")
        if not dataset:
            raise ValueError("dataset must be a non-empty string")
        method = str(payload.get("method") or "").strip()[:64]
        top_k_raw = payload.get("top_k")
        top_k = None
        if top_k_raw is not None:
            if isinstance(top_k_raw, bool) or not isinstance(top_k_raw, int) or top_k_raw <= 0:
                raise ValueError("top_k must be a positive integer")
            top_k = top_k_raw
        selected = [str(item)[:256] for item in (payload.get("selected_service_ids") or [])][:_MAX_FEEDBACK_ID_ITEMS]
        relevant = [str(item)[:256] for item in (payload.get("relevant_service_ids") or [])][:_MAX_FEEDBACK_ID_ITEMS]
        comment = str(payload.get("comment") or "")[:_MAX_FEEDBACK_COMMENT_CHARS]
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "query": query[:2048],
            "dataset": dataset[:256],
            "method": method,
            "top_k": top_k,
            "selected_service_ids": selected,
            "relevant_service_ids": relevant,
            "failed": bool(payload.get("failed", False)),
            "comment": comment,
        }
        feedback_dir = _require_registry().feedback_dir()
        feedback_dir.mkdir(parents=True, exist_ok=True)
        path = feedback_dir / "search_feedback.jsonl"
        line = json.dumps(record, ensure_ascii=False)
        with self._feedback_lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return {"status": "recorded", "path": str(path)}

    def search_stream(self, query: str, method: str,
                      dataset: str = "ToolRet_clean") -> Generator[Dict, None, None]:
        """Streaming search for A2X methods. Yields step dicts then final result."""
        _check_taxonomy(dataset)
        start = time.time()
        mode = method.replace("a2x_", "")
        searcher = self._get_a2x(dataset, mode)

        for msg in searcher.search(query, stream=True):
            if msg["type"] == "step":
                yield msg
            elif msg["type"] == "result":
                msg["elapsed_time"] = round(time.time() - start, 2)
                yield msg


# Module-level singleton — shared by all routers and startup code.
search_service = SearchService()
