"""
SDK LLM Strategy - 标签路由

TagBasedStrategy: 指签过滤部署
"""
from typing import List, Optional, Set, TYPE_CHECKING
from .base_strategy import RoutingStrategy
from .simple_shuffle import SimpleShuffleStrategy
if TYPE_CHECKING:
    from ..core.deployment import Deployment
    from ..core.context import RoutingContext
    from ..core.state import LocalRouterState

class TagBasedStrategy(RoutingStrategy):
    """
    标签路由策略 - 按标签过滤部署

    传入的 deployments 已由 router 按可用性过滤（state 唯一事实源）。

    答法:
    1. 从上下文提取求签
    2. 过滤匹配标签的部署
    3. 从匹配中选择 (可组合其他策略)
    """

    def __init__(
        self,
        fallback_strategy: Optional[RoutingStrategy] = None
    ):
        self.fallback_strategy = fallback_strategy or SimpleShuffleStrategy()

    def _get_request_tags(self, context: "RoutingContext") -> Set[str]:
        """从上下文提取请求标签"""
        # 1. 显式标签
        if context.request_tags:
            return set(context.request_tags)
        # 2. 从kwargs提取
        tags = context.kwargs.get("tags", [])
        if tags:
            return set(tags)
        # 3. 从消息推断 (简化: 使用模型名)
        return {context.model}

    def filter_candidates(
        self,
        deployments: List["Deployment"],
        context: "RoutingContext"
    ) -> List["Deployment"]:
        if not deployments:
            return []
        request_tags = self._get_request_tags(context)
        matched = [
            deployment
            for deployment in deployments
            if deployment.tags and request_tags & set(deployment.tags)
        ]
        return matched or deployments

    async def select_deployment(
        self,
        deployments: List["Deployment"],
        context: "RoutingContext"
    ) -> Optional["Deployment"]:
        """按标签过滤后选择"""
        matched = self.filter_candidates(deployments, context)
        if not matched:
            return None
        # 委托给fallback策略
        return await self.fallback_strategy.select_deployment(matched, context)

    def should_skip_affinity(
        self,
        deployment: "Deployment",
        deployments: List["Deployment"],
        context: "RoutingContext",
    ) -> bool:
        handler = getattr(self.fallback_strategy, "should_skip_affinity", None)
        return bool(handler(deployment, deployments, context)) if callable(handler) else False

    def on_success(self, deployment: "Deployment", latency: float, tokens: int) -> None:
        """成功回调"""
        self.fallback_strategy.on_success(deployment, latency, tokens)

    def on_failure(self, deployment: "Deployment", error: Exception) -> None:
        """失败回调"""
        self.fallback_strategy.on_failure(deployment, error)
