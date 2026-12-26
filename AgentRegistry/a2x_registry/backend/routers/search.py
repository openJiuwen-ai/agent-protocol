"""Search API router — REST endpoint + WebSocket for real-time streaming."""

import asyncio
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from a2x_registry.backend.schemas.models import (
    SearchRequest, SearchResponse, JudgeRequest, JudgeResponse, JudgeResult,
    SearchFeedbackRequest,
)
from a2x_registry.backend.services.search_service import search_service
from a2x_registry.common import feature_flags

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/search", tags=["search"])

_DEFAULT_SEARCH_WORKERS = 4
try:
    _SEARCH_WORKERS = int(os.environ.get("A2X_REGISTRY_SEARCH_WORKERS", "") or _DEFAULT_SEARCH_WORKERS)
except ValueError:
    logger.warning("ignoring invalid A2X_REGISTRY_SEARCH_WORKERS (using %s)", _DEFAULT_SEARCH_WORKERS)
    _SEARCH_WORKERS = _DEFAULT_SEARCH_WORKERS

_executor = ThreadPoolExecutor(max_workers=_SEARCH_WORKERS)


@router.post("", response_model=SearchResponse)
async def search(req: SearchRequest):
    """Synchronous search — returns the full result at once.

    Per-method gating: only the ``vector`` method needs the heavy ML
    extras (numpy / sentence-transformers / chromadb). A2X and
    Traditional are pure-LLM and run on the lite install as long as the
    user has configured ``llm_apikey.json`` and the relevant data
    (taxonomy.json for A2X, service.json for Traditional).
    """
    if req.method == "vector":
        feature_flags.require("vector")
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        _executor,
        lambda: search_service.search(
            query=req.query,
            method=req.method,
            dataset=req.dataset,
            top_k=req.top_k or 10,
            use_cache=not req.bypass_cache,
        ),
    )
    return SearchResponse(**result)


@router.post("/feedback")
async def record_search_feedback(req: SearchFeedbackRequest):
    """Persist one search feedback record for evaluation/tuning."""
    if not req.query.strip():
        raise HTTPException(status_code=422, detail="query must be non-empty")
    if not req.dataset.strip():
        raise HTTPException(status_code=422, detail="dataset must be non-empty")
    if req.top_k is not None and req.top_k <= 0:
        raise HTTPException(status_code=422, detail="top_k must be positive")
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _executor, lambda: search_service.record_feedback(req.model_dump())
    )


@router.post("/judge", response_model=JudgeResponse)
async def judge_relevance(req: JudgeRequest):
    """Use shared LLM to judge whether each service is relevant to the query.

    Pure LLM call — no extras gating. Available on the lite install.
    """
    loop = asyncio.get_event_loop()
    raw = await loop.run_in_executor(
        _executor,
        lambda: search_service.judge_services(req.query, req.services),
    )
    return JudgeResponse(results=[JudgeResult(**r) for r in raw])


@router.websocket("/ws")
async def search_ws(websocket: WebSocket):
    """WebSocket search with real-time A2X navigation step streaming.

    Client sends: {"query": "...", "method": "...", "dataset": "...", "top_k": 10}
    Server sends a sequence of messages:
        {"type": "step",   "data": {"parent_id": "...", "selected": [...], "pruned": [...]}}
        {"type": "result", "data": {results, stats, elapsed_time}}
    On error:
        {"type": "error",  "message": "..."}
    """
    await websocket.accept()
    try:
        raw = await websocket.receive_text()
        req = json.loads(raw)

        query = req.get("query", "")
        method = req.get("method", "a2x_get_all")
        dataset = req.get("dataset", "ToolRet_clean")
        top_k = req.get("top_k", 10)

        # Per-method gating, mirrors the HTTP route. Only the vector method
        # truly needs the [vector] extras; A2X and Traditional are pure
        # LLM. ``FeatureNotInstalledError`` propagates to the existing
        # ``except Exception`` below, which renders ``str(exc)`` (the
        # copy-pasteable install hint) as a WS error message before close.
        if method == "vector":
            feature_flags.require("vector")

        loop = asyncio.get_event_loop()

        if method.startswith("a2x"):
            gen = search_service.search_stream(query=query, method=method, dataset=dataset)

            def next_msg():
                try:
                    return next(gen)
                except StopIteration:
                    return None

            while True:
                msg = await loop.run_in_executor(_executor, next_msg)
                if msg is None:
                    break
                await websocket.send_json({
                    "type": msg["type"],
                    "data": msg,
                })

        else:
            result = await loop.run_in_executor(
                _executor,
                lambda: search_service.search(
                    query=query, method=method, dataset=dataset, top_k=top_k,
                ),
            )
            await websocket.send_json({"type": "result", "data": result})

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")
    except Exception as e:
        import traceback
        logger.error("WebSocket error: %s\n%s", e, traceback.format_exc())
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
