"""Strict fallback-tag filtered routing strategy."""
from typing import List, Optional, TYPE_CHECKING

from .base_strategy import RoutingStrategy
from .ordered_failover import OrderedFailoverStrategy

if TYPE_CHECKING:
    from ..core.context import RoutingContext
    from ..core.deployment import Deployment


class TagFilteredStrategy(RoutingStrategy):
    """Filter deployments by fallback_tag, then delegate selection.

    Deployments passed in are already availability-filtered by the router
    (state is the single source of truth).

    ``model_description`` is intentionally not used for routing. It is carried
    on Deployment for future cluster-level model understanding.
    """
    strict_fallback_errors = True
    fallback_to_first_on_empty_selection = False

    def __init__(
        self,
        fallback_tag: Optional[str] = None,
        fallback_strategy: Optional[RoutingStrategy] = None,
    ):
        self.fallback_tag = fallback_tag
        self.fallback_strategy = fallback_strategy or OrderedFailoverStrategy()

    def _request_fallback_tag(self) -> Optional[str]:
        return str(self.fallback_tag) if self.fallback_tag else None

    def filter_candidates(
        self,
        deployments: List["Deployment"],
        context: "RoutingContext",
    ) -> List["Deployment"]:
        if not deployments:
            return []
        fallback_tag = self._request_fallback_tag()
        if not fallback_tag:
            return deployments
        return [
            deployment
            for deployment in deployments
            if deployment.fallback_tag == fallback_tag
        ]

    async def select_deployment(
        self,
        deployments: List["Deployment"],
        context: "RoutingContext",
    ) -> Optional["Deployment"]:
        candidates = self.filter_candidates(deployments, context)
        if not candidates:
            return None
        return await self.fallback_strategy.select_deployment(candidates, context)

    def should_skip_affinity(
        self,
        deployment: "Deployment",
        deployments: List["Deployment"],
        context: "RoutingContext",
    ) -> bool:
        handler = getattr(self.fallback_strategy, "should_skip_affinity", None)
        return bool(handler(deployment, deployments, context)) if callable(handler) else False

    def on_success(self, deployment: "Deployment", latency: float, tokens: int) -> None:
        self.fallback_strategy.on_success(deployment, latency, tokens)

    def on_failure(self, deployment: "Deployment", error: Exception) -> None:
        self.fallback_strategy.on_failure(deployment, error)
