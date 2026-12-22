"""
SDK LLM Cache - 本地缓存

LocalCache: 纯内存缓存，线程安全，LRU策略
"""
from typing import Dict, Any, Optional, Tuple
from dataclasses import dataclass, field
import math
import time
from threading import Lock
from collections import OrderedDict
from ..utils.exceptions import CacheError

# 最大缓存条目数
DEFAULT_MAX_CACHE_SIZE = 1000
# 默认TTL (秒)
DEFAULT_TTL = 3600


def _require_ttl(value: Any, name: str, *, positive: bool) -> None:
    """校验 TTL。bool 与非数字非法，NaN/Inf 非法。

    positive 为 True 时再拒绝 <= 0，用于 default_ttl。
    单条 ttl 允许 <= 0，表示立即过期。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        kind = "positive number" if positive else "real number"
        raise TypeError(f"{name} must be a {kind}")
    # 整数总是有限的；math.isfinite 会把超大 int 转成 float 而抛 OverflowError
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")


@dataclass
class CacheEntry:
    """缓存条目"""
    value: Any
    ttl: float
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        # 与 set_cache 的显式 ttl 相同：允许 <= 0
        _require_ttl(self.ttl, "ttl", positive=False)

    def is_expired(self, now: float) -> bool:
        """检查是否过期（elapsed >= ttl 即过期，ttl <= 0 视为立即过期）"""
        return now - self.created_at >= self.ttl

class LocalCache:
    """
    本地内存缓存 - 线程安全，LRU策略

    线程安全: 使用Lock保护所有操作
    LRU: 最近使用移至末尾
    OrderedDict: 保时序
    """

    def __init__(
        self,
        max_size: int = DEFAULT_MAX_CACHE_SIZE,
        default_ttl: float = DEFAULT_TTL
    ):
        if not isinstance(max_size, int):
            raise TypeError("max_size must be a positive integer")
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        _require_ttl(default_ttl, "default_ttl", positive=True)
        self._cache: OrderedDict[str, CacheEntry] = OrderedDict()
        self._lock = Lock()
        self.max_size = max_size
        self.default_ttl = default_ttl

    def set_cache(
        self,
        key: str,
        value: Any,
        ttl: Optional[float] = None,
        **kwargs
    ) -> None:
        """设置缓存。ttl 为 None 时使用 default_ttl。"""
        if ttl is not None:
            _require_ttl(ttl, "ttl", positive=False)
        with self._lock:
            # 如果超过最大大小，移除最旧的
            if len(self._cache) >= self.max_size and key not in self._cache:
                self._cache.popitem(last=False)

            entry = CacheEntry(
                value=value,
                ttl=ttl if ttl is not None else self.default_ttl
            )
            self._cache[key] = entry
            # 移至末尾 (最近使用)
            self._cache.move_to_end(key)

    def get_cache(
        self,
        key: str,
        default: Any = None,
        **kwargs
    ) -> Any:
        """获取缓存"""
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return default
            # 检查过期
            if entry.is_expired(time.time()):
                del self._cache[key]
                return default
            # 移至末尾 (最近使用)
            self._cache.move_to_end(key)
            return entry.value

    def delete_cache(self, key: str) -> bool:
        """删除缓存"""
        with self._lock:
            if key in self._cache:
                del self._cache[key]
                return True
            return False

    def clear_cache(self) -> None:
        """清空缓存"""
        with self._lock:
            self._cache.clear()

    def get_cache_with_ttl(self, key: str) -> Tuple[Optional[Any], Optional[float]]:
        """获取缓存并返回剩余TTL"""
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None, None
            now = time.time()
            if entry.is_expired(now):
                del self._cache[key]
                return None, None
            elapsed = now - entry.created_at
            try:
                remaining_ttl = entry.ttl - elapsed
            except OverflowError:
                # 超大 int 不能转 float。按已过去的整秒扣减，返回值仍是 int。
                # int() 向零截断：elapsed 为负（时钟回拨）时不再抛异常。
                # 非有限 elapsed 无法转 int，退回原 ttl。
                if math.isfinite(elapsed):
                    remaining_ttl = entry.ttl - int(elapsed)
                else:
                    remaining_ttl = entry.ttl
            self._cache.move_to_end(key)
            return entry.value, remaining_ttl

    def keys(self) -> list:
        """返回未过期的键。

        判定与 get_cache 相同。本方法只读：过期条目留在缓存里并继续占用
        max_size，由 get_cache / get_cache_with_ttl 或 cleanup_expired 删除。
        """
        with self._lock:
            now = time.time()
            return [
                key for key, entry in self._cache.items()
                if not entry.is_expired(now)
            ]

    def size(self) -> int:
        """返回未过期条目数。判定与 get_cache 相同，不删除过期条目。"""
        with self._lock:
            now = time.time()
            return sum(
                1 for entry in self._cache.values() if not entry.is_expired(now)
            )

    def cleanup_expired(self) -> int:
        """删除已过期条目并返回本次删除数量。

        判定与 get_cache 相同，持锁后再取当前时间。没有过期条目时返回 0，
        未过期条目及其 LRU 顺序保持不变。keys()/size() 不会预先删除。
        """
        expired_keys = []
        with self._lock:
            now = time.time()
            for key, entry in self._cache.items():
                if entry.is_expired(now):
                    expired_keys.append(key)
            for key in expired_keys:
                del self._cache[key]
        return len(expired_keys)

    # ============ 异步方法 ============

    async def async_set_cache(
        self,
        key: str,
        value: Any,
        ttl: Optional[float] = None,
        **kwargs
    ) -> None:
        """异步设置缓存 (实际同步执行)"""
        self.set_cache(key, value, ttl, **kwargs)

    async def async_get_cache(
        self,
        key: str,
        default: Any = None,
        **kwargs
    ) -> Any:
        """异步获取缓存"""
        return self.get_cache(key, default, **kwargs)

    async def async_delete_cache(self, key: str) -> bool:
        """异步删除缓存"""
        return self.delete_cache(key)
