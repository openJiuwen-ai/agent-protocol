"""Tests for completion response caching (LocalCache integration)."""
import asyncio
import time

from httpx import AsyncClient, Request, Response
from httpx._transports.mock import MockTransport

from intelli_router import Deployment, ReliableRouter
from intelli_router.cache.local_cache import LocalCache
from intelli_router.router.base_router import BaseRouter


class CountingTransport:
    def __init__(self, content="Hello!", delay=0.0):
        self.requests = []
        self.delay = delay
        self.content = content

    def handler(self, request: Request) -> Response:
        self.requests.append(request)
        if self.delay:
            time.sleep(self.delay)
        return Response(200, json={
            "id": "chatcmpl-cache",
            "model": "gpt-4o-mini",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": self.content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        })


def attach_mock(router, transport):
    client = AsyncClient(transport=MockTransport(transport.handler), timeout=5.0)
    router._clients = {True: client, False: client}
    router._client = client


def make_dep(dep_id="dep-1", model="gpt-4o-mini"):
    return Deployment(
        id=dep_id,
        model_name=model,
        api_key="sk-test",
        api_base="http://test",
        provider="openai",
        model_id=f"model-{dep_id}",
    )


def test_cache_hit_skips_upstream_and_tracks_stats():
    async def runner():
        transport = CountingTransport()
        router = ReliableRouter(deployments=[make_dep()], enable_cache=True)
        attach_mock(router, transport)
        first = await router.invoke(messages=[{"role": "user", "content": "hi"}])
        second = await router.invoke(messages=[{"role": "user", "content": "hi"}])
        stats = router.cache_stats
        await router.close()
        return first, second, stats, len(transport.requests)

    first, second, stats, request_count = asyncio.run(runner())
    assert request_count == 1
    assert first.content == second.content == "Hello!"
    assert stats["hits"] == 1
    assert stats["misses"] == 1
    assert stats["size"] == 1


def test_cache_miss_on_different_messages_params_or_tools():
    async def runner():
        transport = CountingTransport()
        router = ReliableRouter(
            deployments=[make_dep(), make_dep("dep-2", "gpt-4o")],
            enable_cache=True,
        )
        attach_mock(router, transport)
        await router.invoke(messages=[{"role": "user", "content": "a"}])
        await router.invoke(messages=[{"role": "user", "content": "b"}])
        await router.invoke(messages=[{"role": "user", "content": "a"}], temperature=0.5)
        await router.invoke(
            messages=[{"role": "user", "content": "a"}],
            tools=[{"type": "function", "function": {"name": "lookup", "parameters": {}}}],
        )
        await router.invoke(
            model="gpt-4o",
            messages=[{"role": "user", "content": "a"}],
        )
        await router.close()
        return len(transport.requests)

    assert asyncio.run(runner()) == 5


def test_cache_disabled_by_default_and_bypassible_per_request():
    async def runner():
        transport = CountingTransport()
        router = ReliableRouter(deployments=[make_dep()])
        attach_mock(router, transport)
        await router.invoke(messages=[{"role": "user", "content": "hi"}])
        await router.invoke(messages=[{"role": "user", "content": "hi"}])
        default_count = len(transport.requests)
        await router.close()

        enabled_transport = CountingTransport()
        enabled = ReliableRouter(deployments=[make_dep()], enable_cache=True)
        attach_mock(enabled, enabled_transport)
        await enabled.invoke(messages=[{"role": "user", "content": "hi"}])
        await enabled.invoke(messages=[{"role": "user", "content": "hi"}], use_cache=False)
        await enabled.invoke(messages=[{"role": "user", "content": "hi"}])
        bypass_count = len(enabled_transport.requests)
        stats = enabled.cache_stats
        await enabled.close()
        return default_count, bypass_count, stats

    default_count, bypass_count, stats = asyncio.run(runner())
    assert default_count == 2
    assert bypass_count == 2  # miss, bypass, hit
    assert stats["hits"] == 1
    assert stats["misses"] == 1


def test_cache_ttl_expiry_and_cached_response_is_copy():
    async def runner():
        transport = CountingTransport()
        cache = LocalCache(max_size=8, default_ttl=0.05)
        router = ReliableRouter(
            deployments=[make_dep()],
            cache=cache,
            enable_cache=True,
        )
        attach_mock(router, transport)
        first = await router.invoke(messages=[{"role": "user", "content": "hi"}])
        first.content = "mutated"
        cached = await router.invoke(messages=[{"role": "user", "content": "hi"}])
        await asyncio.sleep(0.08)
        expired = await router.invoke(messages=[{"role": "user", "content": "hi"}])
        count = len(transport.requests)
        await router.close()
        return cached, expired, count

    cached, expired, count = asyncio.run(runner())
    assert cached.content == "Hello!"
    assert expired.content == "Hello!"
    assert count == 2


def test_cache_isolated_between_deployments():
    async def runner():
        transport = CountingTransport()
        router = ReliableRouter(
            deployments=[make_dep("dep-1"), make_dep("dep-2")],
            enable_cache=True,
        )
        attach_mock(router, transport)
        a = await router.completion(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
            deployment=router.deployments[0],
        )
        b = await router.completion(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
            deployment=router.deployments[1],
        )
        await router.close()
        return a, b, len(transport.requests)

    a, b, count = asyncio.run(runner())
    assert count == 2
    assert a["deployment_id"] == "dep-1"
    assert b["deployment_id"] == "dep-2"


def test_base_router_cache_stats_without_cache():
    router = BaseRouter(deployments=[make_dep()])
    assert router.cache_stats == {"hits": 0, "misses": 0, "size": 0}


def test_lru_eviction_through_router():
    async def runner():
        transport = CountingTransport()
        cache = LocalCache(max_size=2)
        router = ReliableRouter(
            deployments=[make_dep()], cache=cache, enable_cache=True
        )
        attach_mock(router, transport)
        await router.invoke(messages=[{"role": "user", "content": "a"}])
        await router.invoke(messages=[{"role": "user", "content": "b"}])
        await router.invoke(messages=[{"role": "user", "content": "a"}])  # hit: b is LRU
        await router.invoke(messages=[{"role": "user", "content": "c"}])  # evicts b
        await router.invoke(messages=[{"role": "user", "content": "b"}])  # miss again
        stats = router.cache_stats
        count = len(transport.requests)
        await router.close()
        return stats, count

    stats, count = asyncio.run(runner())
    assert count == 4
    assert stats == {"hits": 1, "misses": 4, "size": 2}


def test_per_request_use_cache_true_and_cache_ttl_override():
    async def runner():
        transport = CountingTransport()
        cache = LocalCache(default_ttl=60)
        router = ReliableRouter(deployments=[make_dep()], cache=cache)
        attach_mock(router, transport)
        await router.invoke(messages=[{"role": "user", "content": "hi"}], use_cache=True, cache_ttl=0.05)
        hit = await router.invoke(messages=[{"role": "user", "content": "hi"}], use_cache=True)
        await asyncio.sleep(0.08)
        expired = await router.invoke(messages=[{"role": "user", "content": "hi"}], use_cache=True)
        stats = router.cache_stats
        count = len(transport.requests)
        await router.close()
        return hit, expired, stats, count

    hit, expired, stats, count = asyncio.run(runner())
    assert hit.content == expired.content == "Hello!"
    assert count == 2
    assert stats["hits"] == 1
    assert stats["misses"] == 2


def test_cache_hit_does_not_update_state_metrics_and_marks_event():
    from intelli_router.observability.bus import EventBus
    from intelli_router.observability.events import RoutingEventType
    from intelli_router.observability.handler import EventHandler

    class Capture(EventHandler):
        def __init__(self):
            self.events = []

        async def handle_event(self, event):
            self.events.append(event)

    async def runner():
        transport = CountingTransport()
        router = ReliableRouter(deployments=[make_dep()], enable_cache=True)
        attach_mock(router, transport)
        bus = EventBus()
        capture = Capture()
        bus.register(capture)
        router.event_bus = bus
        await router.invoke(messages=[{"role": "user", "content": "hi"}])
        state = router.state
        snapshot = (
            state.total_requests.get("dep-1"),
            state.total_tokens.get("dep-1"),
            len(state.latencies.get("dep-1", [])),
        )
        await router.invoke(messages=[{"role": "user", "content": "hi"}])
        after = (
            state.total_requests.get("dep-1"),
            state.total_tokens.get("dep-1"),
            len(state.latencies.get("dep-1", [])),
        )
        await router.close()
        return snapshot, after, capture.events

    snapshot, after, events = asyncio.run(runner())
    assert snapshot == after
    successes = [e for e in events if e.event_type == RoutingEventType.REQUEST_SUCCEEDED]
    assert len(successes) == 2
    assert successes[0].extra.get("cache_hit") is None
    assert successes[1].extra.get("cache_hit") is True
    assert successes[1].total_tokens == 0


def test_concurrent_invokes_and_close_are_safe():
    async def runner():
        transport = CountingTransport()
        router = ReliableRouter(deployments=[make_dep()], enable_cache=True)
        attach_mock(router, transport)
        results = await asyncio.gather(*[
            router.invoke(messages=[{"role": "user", "content": f"m{i}"}])
            for i in range(8)
        ])
        stats = router.cache_stats
        await router.close()
        hit_after_close = await router.invoke(
            messages=[{"role": "user", "content": "m0"}]
        )
        await router.close()
        return results, stats, hit_after_close, len(transport.requests)

    results, stats, hit_after_close, count = asyncio.run(runner())
    assert len(results) == 8
    assert stats == {"hits": 0, "misses": 8, "size": 8}
    assert hit_after_close.content == "Hello!"
    assert count == 8
