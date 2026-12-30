"""
SDK LLM Strategy Module

"""
from typing import Union, Literal, Optional
from .base_strategy import RoutingStrategy
from .simple_shuffle import SimpleShuffleStrategy
from .lowest_latency import LowestLatencyStrategy
from .tag_based import TagBasedStrategy
from .ordered_failover import OrderedFailoverStrategy
from .tag_filtered import TagFilteredStrategy
from .token_aware import TokenAwareStrategy
from .rate_limit_aware import RateLimitAwareStrategy
from .adaptive import AdaptiveStrategy
from .session_affinity import SessionAffinityStrategy, SessionAffinityTracker

from ..core.state import LocalRouterState

StrategyType = Literal[
    "simple-shuffle",
    "lowest-latency",
    "tag-based",
    "ordered-failover",
    "tag-filtered",
    "token-aware",
    "rate-limit-aware",
    "adaptive",
]

__all__ = [
    "RoutingStrategy", "SimpleShuffleStrategy", "LowestLatencyStrategy", "TagBasedStrategy",
    "OrderedFailoverStrategy", "TagFilteredStrategy",
    "TokenAwareStrategy", "RateLimitAwareStrategy", "AdaptiveStrategy",
    "SessionAffinityStrategy", "SessionAffinityTracker",
    "StrategyType", "create_strategy"
]

def create_strategy(
    strategy_type: Union[StrategyType, str],
    state: Optional[LocalRouterState] = None,
    session_affinity: bool = False,
    session_ttl: float = 1800.0,
    affinity_cleanup_interval: float = 60.0,
    **kwargs
) -> RoutingStrategy:
    """创建策略实例。

    ``session_affinity=True`` 时，除已内置会话亲和的 ``adaptive`` 外，其余
    内置策略会被 ``SessionAffinityStrategy`` 包装，复用共享 ``state`` 中的
    session -> deployment 映射。
    """
    if strategy_type == "simple-shuffle":
        strategy = SimpleShuffleStrategy(**kwargs)
    elif strategy_type == "lowest-latency":
        if state is None:
            raise ValueError("lowest-latency strategy requires state")
        strategy = LowestLatencyStrategy(state=state, **kwargs)
    elif strategy_type == "tag-based":
        strategy = TagBasedStrategy(**kwargs)
    elif strategy_type == "ordered-failover":
        strategy = OrderedFailoverStrategy(**kwargs)
    elif strategy_type == "tag-filtered":
        strategy = TagFilteredStrategy(**kwargs)
    elif strategy_type == "token-aware":
        if state is None:
            raise ValueError("token-aware strategy requires state")
        strategy = TokenAwareStrategy(state=state, **kwargs)
    elif strategy_type == "rate-limit-aware":
        if state is None:
            raise ValueError("rate-limit-aware strategy requires state")
        strategy = RateLimitAwareStrategy(state=state, **kwargs)
    elif strategy_type == "adaptive":
        if state is None:
            raise ValueError("adaptive strategy requires state")
        return AdaptiveStrategy(
            state=state,
            session_ttl=session_ttl,
            session_cleanup_interval=affinity_cleanup_interval,
            **kwargs
        )
    else:
        raise ValueError(f"Unknown strategy: {strategy_type}")
    if session_affinity and not isinstance(strategy, AdaptiveStrategy):
        return SessionAffinityStrategy(
            strategy,
            state=state,
            session_ttl=session_ttl,
            cleanup_interval=affinity_cleanup_interval,
        )
    return strategy
