"""Tests for intelli_router.cache.local_cache."""
import time
import threading
import pytest
from intelli_router.cache.local_cache import CacheEntry, LocalCache


# -------- CacheEntry --------

def test_cache_entry_is_expired():
    entry = CacheEntry(value="v", ttl=0.1, created_at=time.time() - 1)
    assert entry.is_expired(time.time()) is True


def test_cache_entry_not_expired():
    entry = CacheEntry(value="v", ttl=3600, created_at=time.time())
    assert entry.is_expired(time.time()) is False


def test_cache_entry_zero_ttl_is_expired():
    entry = CacheEntry(value="v", ttl=0, created_at=time.time())
    assert entry.is_expired(time.time()) is True


@pytest.mark.parametrize(
    ("ttl", "exc", "match"),
    [(False, TypeError, "real number"), (float("nan"), ValueError, "finite")],
)
def test_cache_entry_rejects_invalid_ttl(ttl, exc, match):
    with pytest.raises(exc, match=match):
        CacheEntry(value="v", ttl=ttl)


# -------- LocalCache --------

def test_set_and_get(empty_cache):
    empty_cache.set_cache("key", "value")
    assert empty_cache.get_cache("key") == "value"


@pytest.mark.parametrize("max_size", [0, -1, -10])
def test_non_positive_capacity_is_rejected(max_size):
    with pytest.raises(ValueError, match="positive"):
        LocalCache(max_size=max_size)


@pytest.mark.parametrize("max_size", [1.5, "2"])
def test_non_integer_capacity_is_rejected(max_size):
    with pytest.raises(TypeError, match="positive integer"):
        LocalCache(max_size=max_size)


@pytest.mark.parametrize("default_ttl", [True, False, None, "60"])
def test_non_numeric_default_ttl_is_rejected(default_ttl):
    with pytest.raises(TypeError, match="positive number"):
        LocalCache(default_ttl=default_ttl)


@pytest.mark.parametrize("default_ttl", [0, -1, 0.0, -0.0])
def test_non_positive_default_ttl_is_rejected(default_ttl):
    with pytest.raises(ValueError, match="must be positive"):
        LocalCache(default_ttl=default_ttl)


@pytest.mark.parametrize("default_ttl", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_default_ttl_is_rejected(default_ttl):
    with pytest.raises(ValueError, match="finite"):
        LocalCache(default_ttl=default_ttl)


def test_large_integer_ttl_is_accepted():
    """超大整数 TTL 是有限值，不应在校验时因转 float 抛 OverflowError。"""
    big = 10**400
    cache = LocalCache(default_ttl=big)
    cache.set_cache("k", 1)
    assert cache.get_cache("k") == 1
    cache.set_cache("m", 2, ttl=big)
    assert cache.get_cache("m") == 2
    assert sorted(cache.keys()) == ["k", "m"]
    assert cache.size() == 2
    assert CacheEntry(value="v", ttl=big).ttl == big


def test_get_default(empty_cache):
    assert empty_cache.get_cache("missing", default=42) == 42


def test_delete_existing(empty_cache):
    empty_cache.set_cache("key", "value")
    assert empty_cache.delete_cache("key") is True
    assert empty_cache.get_cache("key") is None


def test_delete_missing(empty_cache):
    assert empty_cache.delete_cache("nonexistent") is False


def test_clear(empty_cache):
    empty_cache.set_cache("a", 1)
    empty_cache.set_cache("b", 2)
    empty_cache.clear_cache()
    assert empty_cache.size() == 0


def test_size(empty_cache):
    assert empty_cache.size() == 0
    empty_cache.set_cache("a", 1)
    assert empty_cache.size() == 1
    empty_cache.set_cache("b", 2)
    assert empty_cache.size() == 2


def test_keys(empty_cache):
    empty_cache.set_cache("a", 1)
    empty_cache.set_cache("b", 2)
    keys = empty_cache.keys()
    assert "a" in keys
    assert "b" in keys


def test_keys_and_size_skip_expired_until_cleanup(empty_cache):
    """过期判定与 get_cache 一致；keys/size 不删除，cleanup 仍能计到这些条目。"""
    empty_cache.set_cache("a", 1, ttl=3600)
    empty_cache.set_cache("dead", 2, ttl=0)
    empty_cache.set_cache("c", 3, ttl=-1)
    assert empty_cache.keys() == ["a"]
    assert empty_cache.size() == 1
    assert empty_cache.cleanup_expired() == 2
    assert empty_cache.keys() == ["a"]
    assert empty_cache.get_cache("a") == 1


def test_lru_eviction(small_cache):
    """max_size=3, insert 4 keys -> oldest evicted."""
    small_cache.set_cache("a", 1)
    small_cache.set_cache("b", 2)
    small_cache.set_cache("c", 3)
    small_cache.set_cache("d", 4)
    assert small_cache.size() == 3
    assert small_cache.get_cache("a") is None  # evicted
    assert small_cache.get_cache("b") == 2
    assert small_cache.get_cache("c") == 3
    assert small_cache.get_cache("d") == 4


def test_lru_reorder_on_get(small_cache):
    """Accessing key 'a' moves it to recently used, 'b' gets evicted."""
    small_cache.set_cache("a", 1)
    small_cache.set_cache("b", 2)
    small_cache.set_cache("c", 3)
    # Access 'a' -> becomes recently used
    small_cache.get_cache("a")
    small_cache.set_cache("d", 4)  # should evict 'b' (LRU)
    assert small_cache.get_cache("a") == 1
    assert small_cache.get_cache("b") is None  # evicted
    assert small_cache.get_cache("c") == 3
    assert small_cache.get_cache("d") == 4


def test_set_existing_key_no_eviction(small_cache):
    """Overwriting existing key should not trigger eviction."""
    small_cache.set_cache("a", 1)
    small_cache.set_cache("b", 2)
    small_cache.set_cache("c", 3)
    small_cache.set_cache("a", 99)  # overwrite, not new
    assert small_cache.size() == 3
    assert small_cache.get_cache("a") == 99


def test_ttl_expiry(short_ttl_cache):
    short_ttl_cache.set_cache("key", "value")
    time.sleep(0.02)  # wait past TTL
    assert short_ttl_cache.get_cache("key") is None


# -------- TTL 语义 (意见 20) --------

def test_set_cache_ttl_zero_means_immediately_expired(empty_cache):
    """ttl=0 是合法值（立即过期），不得被静默替换成默认 TTL。"""
    empty_cache.set_cache("key", "value", ttl=0)
    assert empty_cache.get_cache("key") is None


def test_set_cache_ttl_zero_expired_for_get_cache_with_ttl(empty_cache):
    empty_cache.set_cache("key", "value", ttl=0)
    val, remaining = empty_cache.get_cache_with_ttl("key")
    assert val is None
    assert remaining is None


def test_set_cache_negative_ttl_means_immediately_expired(empty_cache):
    empty_cache.set_cache("key", "value", ttl=-1)
    assert empty_cache.get_cache("key") is None


@pytest.mark.parametrize("ttl", [True, False, "1"])
def test_set_cache_rejects_non_numeric_ttl(empty_cache, ttl):
    empty_cache.set_cache("keep", 1)
    with pytest.raises(TypeError, match="real number"):
        empty_cache.set_cache("bad", 2, ttl=ttl)
    assert empty_cache.get_cache("keep") == 1
    assert empty_cache.size() == 1


def test_set_cache_rejects_non_finite_ttl_before_eviction(small_cache):
    small_cache.set_cache("a", 1)
    small_cache.set_cache("b", 2)
    small_cache.set_cache("c", 3)
    with pytest.raises(ValueError, match="finite"):
        small_cache.set_cache("d", 4, ttl=float("inf"))
    assert small_cache.size() == 3
    assert small_cache.get_cache("a") == 1


def test_set_cache_ttl_zero_entry_removed_by_cleanup(empty_cache):
    empty_cache.set_cache("zero", "v", ttl=0)
    assert empty_cache.cleanup_expired() == 1
    assert empty_cache.size() == 0


def test_set_cache_ttl_none_falls_back_to_default_ttl():
    """ttl=None（未提供）仍使用 default_ttl，行为不变。"""
    cache = LocalCache(max_size=10, default_ttl=0.01)
    cache.set_cache("key", "value")  # 未传 ttl
    assert cache.get_cache("key") == "value"  # 默认 TTL 内可命中
    time.sleep(0.02)
    assert cache.get_cache("key") is None  # 默认 TTL 到期后过期


def test_set_cache_explicit_ttl_overrides_default():
    """显式 ttl（含 0 之外的任意值）优先于 default_ttl。"""
    cache = LocalCache(max_size=10, default_ttl=0.01)
    cache.set_cache("key", "value", ttl=3600)
    time.sleep(0.02)
    assert cache.get_cache("key") == "value"


def test_set_cache_ttl_zero_async_path_too():
    import asyncio

    cache = LocalCache(max_size=10, default_ttl=3600)

    async def run():
        await cache.async_set_cache("key", "value", ttl=0)
        return await cache.async_get_cache("key")

    assert asyncio.run(run()) is None


def test_get_cache_with_ttl_valid(empty_cache):
    empty_cache.set_cache("key", "value", ttl=3600)
    val, ttl = empty_cache.get_cache_with_ttl("key")
    assert val == "value"
    assert ttl is not None
    assert ttl > 0


@pytest.mark.parametrize("ttl", [3600, 3600.5, 10**308])
def test_get_cache_with_ttl_convertible_ttl_stays_float(empty_cache, ttl):
    """未超出 float 范围的 int/float TTL，剩余值类型仍是 float。"""
    empty_cache.set_cache("key", "value", ttl=ttl)
    val, remaining = empty_cache.get_cache_with_ttl("key")
    assert val == "value"
    assert type(remaining) is float
    assert remaining > 0


@pytest.mark.parametrize("ttl", [10**309, 10**400])
def test_get_cache_with_ttl_oversized_integer_ttl(ttl):
    """超大整数 TTL 不能转 float；显式 ttl 与 default_ttl 都应返回剩余整数 TTL。"""
    cache = LocalCache(default_ttl=ttl)
    cache.set_cache("from_default", "d")
    val, remaining = cache.get_cache_with_ttl("from_default")
    assert val == "d"
    assert type(remaining) is int
    assert 0 < remaining <= ttl

    cache.set_cache("explicit", "e", ttl=ttl)
    val, remaining = cache.get_cache_with_ttl("explicit")
    assert val == "e"
    assert type(remaining) is int
    assert 0 < remaining <= ttl


def test_get_cache_with_ttl_missing(empty_cache):
    val, ttl = empty_cache.get_cache_with_ttl("nonexistent")
    assert val is None
    assert ttl is None


def test_get_cache_with_ttl_expired(short_ttl_cache):
    short_ttl_cache.set_cache("key", "value")
    time.sleep(0.02)
    val, ttl = short_ttl_cache.get_cache_with_ttl("key")
    assert val is None
    assert ttl is None


def test_cleanup_expired(empty_cache):
    empty_cache.set_cache("expired_key", "v", ttl=0.001)
    empty_cache.set_cache("good_key", "v", ttl=3600)
    time.sleep(0.01)
    cleaned = empty_cache.cleanup_expired()
    assert cleaned >= 1
    assert empty_cache.get_cache("good_key") == "v"


def test_cleanup_expired_none(empty_cache):
    empty_cache.set_cache("a", 1, ttl=3600)
    assert empty_cache.cleanup_expired() == 0


@pytest.mark.asyncio
async def test_async_set_cache_rejects_bool_ttl(empty_cache):
    with pytest.raises(TypeError, match="real number"):
        await empty_cache.async_set_cache("k", "v", ttl=True)
    assert empty_cache.size() == 0


@pytest.mark.asyncio
async def test_async_set_and_get(empty_cache):
    await empty_cache.async_set_cache("async_key", "async_val")
    val = await empty_cache.async_get_cache("async_key")
    assert val == "async_val"


@pytest.mark.asyncio
async def test_async_delete(empty_cache):
    await empty_cache.async_set_cache("del_key", "val")
    assert await empty_cache.async_delete_cache("del_key") is True
    assert await empty_cache.async_get_cache("del_key") is None
    assert await empty_cache.async_delete_cache("nonexistent") is False


def test_thread_safety():
    """Concurrent writes should not corrupt cache."""
    cache = LocalCache(max_size=100)
    errors = []

    def worker(key_prefix):
        try:
            for i in range(100):
                cache.set_cache(f"{key_prefix}_{i}", i)
                cache.get_cache(f"{key_prefix}_{i}")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(f"t{t}",)) for t in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(errors) == 0
    assert cache.size() > 0
