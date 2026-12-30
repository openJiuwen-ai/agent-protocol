"""Session-affinity routing support reusable across routing strategies."""
from __future__ import annotations

import time
from typing import List, Optional, TYPE_CHECKING

from .base_strategy import RoutingStrategy

if TYPE_CHECKING:
    from ..core.context import RoutingContext
    from ..core.deployment import Deployment
    from ..core.state import LocalRouterState


class SessionAffinityTracker:
    """Track session -> deployment affinity in the shared router state."""

    DEFAULT_SESSION_TTL = 1800  # 30 minutes

    def __init__(
        self,
        state: "LocalRouterState",
        session_ttl: float = DEFAULT_SESSION_TTL,
        cleanup_interval: float = 60.0,
    ):
        self.state = state
        self.session_ttl = session_ttl
        self.cleanup_interval = cleanup_interval
        self._last_cleanup_time = time.time()

    def get_affinity_deployment(
        self,
        session_id: str,
        available: List["Deployment"],
        now: Optional[float] = None,
    ) -> Optional["Deployment"]:
        if not session_id:
            return None
        now = time.time() if now is None else now
        if (now - self._last_cleanup_time) >= self.cleanup_interval:
            self.cleanup_expired_sessions(now)
            self._last_cleanup_time = now
        with self.state.lock:
            cached_dep_id = self.state.session_deployment_map.get(session_id)
            last_seen = self.state.session_timestamps.get(session_id)
            if (
                cached_dep_id
                and last_seen is not None
                and now - last_seen > self.session_ttl
            ):
                self.state.session_deployment_map.pop(session_id, None)
                self.state.session_timestamps.pop(session_id, None)
                return None
        if not cached_dep_id:
            return None
        for dep in available:
            if dep.id == cached_dep_id:
                with self.state.lock:
                    if self.state.session_deployment_map.get(session_id) == cached_dep_id:
                        self.state.session_timestamps[session_id] = now
                return dep
        return None

    def update_session_mapping(self, session_id: str, deployment_id: str, now: Optional[float] = None) -> None:
        if not session_id:
            return
        now = time.time() if now is None else now
        with self.state.lock:
            self.state.session_deployment_map[session_id] = deployment_id
            self.state.session_timestamps[session_id] = now

    def cleanup_expired_sessions(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self.state.lock:
            expired = [
                sid for sid, timestamp in self.state.session_timestamps.items()
                if now - timestamp > self.session_ttl
            ]
            for sid in expired:
                self.state.session_deployment_map.pop(sid, None)
                self.state.session_timestamps.pop(sid, None)


class SessionAffinityStrategy(RoutingStrategy):
    """Wrap any strategy and prefer the previous deployment for a session_id.

    On a session hit whose deployment is still available, the inner strategy is
    consulted through ``should_skip_affinity`` so quota-, rate-limit- or
    latency-aware strategies can release a stale pin; otherwise the inner
    strategy is skipped. When affinity yields or misses, the inner strategy
    chooses a deployment and the session mapping is refreshed. Without a
    session_id the wrapper is fully transparent.
    """

    def __init__(
        self,
        inner: RoutingStrategy,
        state: Optional["LocalRouterState"] = None,
        session_ttl: float = SessionAffinityTracker.DEFAULT_SESSION_TTL,
        cleanup_interval: float = 60.0,
    ):
        if inner is None:
            raise ValueError("inner strategy is required")
        resolved_state = state if state is not None else getattr(inner, "state", None)
        if resolved_state is None:
            from ..core.state import LocalRouterState
            resolved_state = LocalRouterState()
        self.inner = inner
        self.state = resolved_state
        self.session_ttl = session_ttl
        self.strict_fallback_errors = getattr(inner, "strict_fallback_errors", False)
        self.fallback_to_first_on_empty_selection = getattr(
            inner, "fallback_to_first_on_empty_selection", True
        )
        self.tracker = SessionAffinityTracker(
            self.state, session_ttl=session_ttl, cleanup_interval=cleanup_interval
        )

    async def select_deployment(
        self,
        deployments: List["Deployment"],
        context: "RoutingContext",
    ) -> Optional["Deployment"]:
        if not deployments:
            return None
        now = time.time()
        kwargs = getattr(context, "kwargs", None) or {}
        session_id = kwargs.get("session_id")
        filter_candidates = getattr(self.inner, "filter_candidates", None)
        candidates = deployments
        if callable(filter_candidates):
            candidates = filter_candidates(deployments, context)
        if not candidates:
            return None
        if session_id:
            affinity = self.tracker.get_affinity_deployment(session_id, candidates, now)
            if affinity is not None:
                should_skip_affinity = getattr(self.inner, "should_skip_affinity", None)
                if not callable(should_skip_affinity) or not should_skip_affinity(
                    affinity, candidates, context
                ):
                    return affinity
        selected = await self.inner.select_deployment(candidates, context)
        if selected is not None and session_id:
            self.tracker.update_session_mapping(session_id, selected.id, now)
        return selected

    def on_success(self, deployment: "Deployment", latency: float, tokens: int) -> None:
        self.inner.on_success(deployment, latency, tokens)

    def on_failure(self, deployment: "Deployment", error: Exception) -> None:
        self.inner.on_failure(deployment, error)
