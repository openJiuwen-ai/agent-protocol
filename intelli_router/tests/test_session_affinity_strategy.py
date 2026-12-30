"""Tests for reusable SessionAffinityStrategy and factory wiring."""
import time

import pytest

from intelli_router.core.context import RoutingContext
from intelli_router.core.deployment import Deployment
from intelli_router.core.state import LocalRouterState, RPMTracker, TokenUsage
from intelli_router.strategy import (
    AdaptiveStrategy,
    LowestLatencyStrategy,
    RateLimitAwareStrategy,
    SessionAffinityStrategy,
    TokenAwareStrategy,
    create_strategy,
)


def make_dep(dep_id, model="gpt-4", tags=None, fallback_tag=None):
    return Deployment(
        id=dep_id,
        model_name=model,
        api_key="sk-test",
        api_base="http://test",
        provider="openai",
        tags=list(tags or []),
        fallback_tag=fallback_tag,
    )


class FixedStrategy:
    """Inner strategy that always picks a nominated deployment."""

    def __init__(self, pick_id):
        self.pick_id = pick_id
        self.calls = 0
        self.success_calls = 0
        self.failure_calls = 0

    async def select_deployment(self, deployments, context):
        self.calls += 1
        for d in deployments:
            if d.id == self.pick_id:
                return d
        return deployments[0] if deployments else None

    def on_success(self, deployment, latency, tokens):
        self.success_calls += 1

    def on_failure(self, deployment, error):
        self.failure_calls += 1


@pytest.mark.asyncio
async def test_session_affinity_reuses_deployment_and_skips_inner():
    state = LocalRouterState()
    inner = FixedStrategy("d1")
    strategy = SessionAffinityStrategy(inner, state=state)
    deps = [make_dep("d1"), make_dep("d2")]
    ctx = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1"})

    first = await strategy.select_deployment(deps, ctx)
    assert first.id == "d1"
    assert inner.calls == 1

    inner.pick_id = "d2"
    second = await strategy.select_deployment(deps, ctx)
    assert second.id == "d1"
    assert inner.calls == 1  # affinity hit skipped inner strategy
    assert state.session_deployment_map["s1"] == "d1"


@pytest.mark.asyncio
async def test_session_affinity_falls_back_when_target_unavailable_and_refreshes():
    state = LocalRouterState()
    inner = FixedStrategy("d1")
    strategy = SessionAffinityStrategy(inner, state=state)
    d1, d2 = make_dep("d1"), make_dep("d2")
    ctx = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1"})

    assert (await strategy.select_deployment([d1, d2], ctx)).id == "d1"
    inner.pick_id = "d2"
    fallback = await strategy.select_deployment([d2], ctx)
    assert fallback.id == "d2"
    assert inner.calls == 2
    assert state.session_deployment_map["s1"] == "d2"


@pytest.mark.asyncio
async def test_session_affinity_ttl_expiry_and_no_session_is_transparent():
    state = LocalRouterState()
    inner = FixedStrategy("d1")
    strategy = SessionAffinityStrategy(inner, state=state, session_ttl=0.01)
    d1, d2 = make_dep("d1"), make_dep("d2")
    ctx = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1"})
    await strategy.select_deployment([d1, d2], ctx)
    inner.pick_id = "d2"
    await strategy.select_deployment([d1, d2], ctx)
    assert state.session_deployment_map["s1"] == "d1"
    await __import__("asyncio").sleep(0.02)
    selected = await strategy.select_deployment([d1, d2], ctx)
    assert selected.id == "d2"
    assert state.session_deployment_map["s1"] == "d2"

    calls_before = inner.calls
    no_session_ctx = RoutingContext(model="gpt-4", messages=[])
    await strategy.select_deployment([d1, d2], no_session_ctx)
    assert inner.calls == calls_before + 1
    assert len(state.session_deployment_map) == 1


@pytest.mark.asyncio
async def test_session_affinity_delegates_callbacks():
    inner = FixedStrategy("d1")
    strategy = SessionAffinityStrategy(inner, state=LocalRouterState())
    dep = make_dep("d1")
    strategy.on_success(dep, 0.1, 10)
    strategy.on_failure(dep, RuntimeError("x"))
    assert inner.success_calls == 1
    assert inner.failure_calls == 1


@pytest.mark.asyncio
async def test_create_strategy_wraps_with_session_affinity():
    state = LocalRouterState()
    strategy = create_strategy(
        "lowest-latency",
        state=state,
        session_affinity=True,
        exploration_ratio=0.0,
    )
    assert isinstance(strategy, SessionAffinityStrategy)
    assert strategy.state is state
    deps = [make_dep("d1"), make_dep("d2")]
    ctx = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "abc"})
    first = await strategy.select_deployment(deps, ctx)
    assert first is not None
    assert state.session_deployment_map["abc"] == first.id


def test_create_strategy_adaptive_keeps_builtin_affinity():
    state = LocalRouterState()
    strategy = create_strategy("adaptive", state=state, session_affinity=True, exploration_ratio=0.0)
    assert isinstance(strategy, AdaptiveStrategy)
    assert not isinstance(strategy, SessionAffinityStrategy)


def test_reliable_router_session_affinity_integration(monkeypatch):
    import asyncio
    import json
    from httpx import AsyncClient, Request, Response
    from httpx._transports.mock import MockTransport
    from intelli_router import ReliableRouter

    seen = []

    def handler(request: Request) -> Response:
        body = json.loads(request.content)
        seen.append(body)
        return Response(200, json={
            "id": "chatcmpl-1",
            "model": "gpt-4",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    async def runner():
        router = ReliableRouter(
            deployments=[make_dep("d1"), make_dep("d2")],
            strategy="lowest-latency",
            session_affinity=True,
            exploration_ratio=0.0,
        )
        client = AsyncClient(transport=MockTransport(handler), timeout=5.0)
        router._clients = {True: client, False: client}
        router._client = client
        first = await router.completion(
            model="gpt-4", messages=[{"role": "user", "content": "hi"}], session_id="sess-1"
        )
        # Make d2 strictly faster; latency-aware affinity must yield and
        # refresh the session mapping to d2.
        router.state.on_success("d2", 0.001, 10)
        second = await router.completion(
            model="gpt-4", messages=[{"role": "user", "content": "hi"}], session_id="sess-1"
        )
        await router.close()
        return first, second, router.state

    first, second, state = asyncio.run(runner())
    assert first["deployment_id"] == "d1"
    assert second["deployment_id"] == "d2"
    assert state.session_deployment_map["sess-1"] == "d2"
    assert all("session_id" not in body for body in seen)


@pytest.mark.asyncio
async def test_session_affinity_respects_inner_tag_filter_when_session_tags_change():
    from intelli_router.strategy import TagBasedStrategy

    state = LocalRouterState()
    strategy = SessionAffinityStrategy(TagBasedStrategy(), state=state)
    dep_a = make_dep("da", tags=["a"])
    dep_b = make_dep("db", tags=["b"])
    ctx_a = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1", "tags": ["a"]})
    ctx_b = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1", "tags": ["b"]})

    assert (await strategy.select_deployment([dep_a, dep_b], ctx_a)).id == "da"
    assert (await strategy.select_deployment([dep_a, dep_b], ctx_b)).id == "db"
    assert state.session_deployment_map["s1"] == "db"


@pytest.mark.asyncio
async def test_session_affinity_yields_when_token_quota_is_exhausted():
    state = LocalRouterState()
    state.token_usage["d1"] = TokenUsage(limit=2000, used=500)   # 1500 remaining
    state.token_usage["d2"] = TokenUsage(limit=2000, used=1000)  # 1000 remaining
    inner = TokenAwareStrategy(state=state, token_threshold=1000, exploration_ratio=0.0)
    strategy = SessionAffinityStrategy(inner, state=state)
    dep1, dep2 = make_dep("d1"), make_dep("d2")
    ctx = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1"})

    first = await strategy.select_deployment([dep1, dep2], ctx)
    assert first.id == "d1"
    assert state.session_deployment_map["s1"] == "d1"

    state.token_usage["d1"].used = 2000  # exhausted; d2 still has 1000
    second = await strategy.select_deployment([dep1, dep2], ctx)
    assert second.id == "d2"
    assert state.session_deployment_map["s1"] == "d2"


@pytest.mark.asyncio
async def test_session_affinity_yields_when_rpm_quota_is_exhausted():
    state = LocalRouterState()
    state.rpm_tracker["d1"] = RPMTracker(rpm_limit=4)
    state.rpm_tracker["d2"] = RPMTracker(rpm_limit=2)
    inner = RateLimitAwareStrategy(state=state, rpm_threshold=1, exploration_ratio=0.0)
    strategy = SessionAffinityStrategy(inner, state=state)
    dep1, dep2 = make_dep("d1"), make_dep("d2")
    ctx = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1"})

    first = await strategy.select_deployment([dep1, dep2], ctx)
    assert first.id == "d1"
    assert state.session_deployment_map["s1"] == "d1"

    for _ in range(4):
        state.rpm_tracker["d1"].add_request()
    second = await strategy.select_deployment([dep1, dep2], ctx)
    assert second.id == "d2"
    assert state.session_deployment_map["s1"] == "d2"


@pytest.mark.asyncio
async def test_session_affinity_yields_when_latency_degrades():
    state = LocalRouterState()
    inner = LowestLatencyStrategy(state=state, exploration_ratio=0.0)
    strategy = SessionAffinityStrategy(inner, state=state)
    dep1, dep2 = make_dep("d1"), make_dep("d2")
    ctx = RoutingContext(model="gpt-4", messages=[], kwargs={"session_id": "s1"})

    state.on_success("d1", latency=0.01, tokens=10)
    state.on_success("d2", latency=1.0, tokens=10)
    first = await strategy.select_deployment([dep1, dep2], ctx)
    assert first.id == "d1"
    assert state.session_deployment_map["s1"] == "d1"

    # d1 degrades while d2 stays fast; affinity must follow the new winner.
    state.on_success("d1", latency=2.0, tokens=10)
    state.on_success("d1", latency=2.0, tokens=10)
    second = await strategy.select_deployment([dep1, dep2], ctx)
    assert second.id == "d2"
    assert state.session_deployment_map["s1"] == "d2"


def test_session_affinity_forwards_inner_policy_capabilities():
    from intelli_router.strategy import OrderedFailoverStrategy, TagFilteredStrategy

    tag_filtered = SessionAffinityStrategy(TagFilteredStrategy(fallback_tag="paid"))
    assert tag_filtered.strict_fallback_errors is True
    assert tag_filtered.fallback_to_first_on_empty_selection is False

    ordered = SessionAffinityStrategy(OrderedFailoverStrategy())
    assert ordered.strict_fallback_errors is True
    assert ordered.fallback_to_first_on_empty_selection is True


def test_create_strategy_adaptive_forwards_session_ttl_and_cleanup_interval():
    state = LocalRouterState()
    strategy = create_strategy(
        "adaptive",
        state=state,
        session_affinity=True,
        session_ttl=15,
        affinity_cleanup_interval=2,
        exploration_ratio=0.0,
    )
    assert isinstance(strategy, AdaptiveStrategy)
    assert strategy._session_tracker.session_ttl == 15
    assert strategy._session_tracker.cleanup_interval == 2
