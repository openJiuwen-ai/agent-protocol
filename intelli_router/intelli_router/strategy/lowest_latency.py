"""
SDK LLM Strategy - 最低延迟

LowestLatencyStrategy: 选择平均延迟最低的部署
"""
from typing import List, Optional, TYPE_CHECKING
from .base_strategy import RoutingStrategy
if TYPE_CHECKING:
    from ..core.deployment import Deployment
    from ..core.context import RoutingContext
    from ..core.state import LocalRouterState

class LowestLatencyStrategy(RoutingStrategy):
    """
    最低延迟策略 - 选择平均延迟最低的部署

    传入的 deployments 已由 router 按可用性过滤（state 唯一事实源）。

    答法:
    1. 获每个部署的平均归一化延迟
    2. 择延迟最低的
    """

    def __init__(
        self,
        state: "LocalRouterState",
        exploration_ratio: float = 0.1
    ):
        self.state = state
        self.exploration_ratio = exploration_ratio

    async def select_deployment(
        self,
        deployments: List["Deployment"],
        context: "RoutingContext"
    ) -> Optional["Deployment"]:
        """选择延迟最低的部署"""
        if not deployments:
            return None
        # 探索: 随机选择一个
        import random
        if random.random() < self.exploration_ratio:
            return random.choice(deployments)
        # 利用: 择延迟最低的
        best_deployment = None
        best_latency = float('inf')
        for d in deployments:
            avg_latency = self.state.get_average_latency(d.id)
            if avg_latency < best_latency:
                best_latency = avg_latency
                best_deployment = d
        return best_deployment or deployments[0]

    def should_skip_affinity(
        self,
        deployment: "Deployment",
        deployments: List["Deployment"],
        context: "RoutingContext"
    ) -> bool:
        """Release affinity when another candidate has lower average latency."""
        latency = self.state.get_average_latency(deployment.id)
        return any(
            self.state.get_average_latency(other.id) < latency
            for other in deployments
            if other.id != deployment.id
        )

    def on_success(self, deployment: "Deployment", latency: float, tokens: int) -> None:
        """成功回调 - 无额外策略状态（router 层已统一更新 state）"""
        pass

    def on_failure(self, deployment: "Deployment", error: Exception) -> None:
        """失败回调 - 无额外策略状态（router 层已统一更新 state）"""
        pass
