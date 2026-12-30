"""Tests for intelli_router.core.context."""
from intelli_router.core.context import RoutingContext
from intelli_router.core.deployment import Deployment


def test_default_values():
    ctx = RoutingContext(model="gpt-4", messages=[{"role": "user", "content": "hi"}])
    assert ctx.kwargs == {}
    assert ctx.selected_deployment is None
    assert ctx.attempted_deployments == []
    assert ctx.end_time is None
    assert ctx.response is None
    assert ctx.error is None
    assert ctx.request_tags == []


def test_mark_attempt():
    dep = Deployment(model_name="m", api_key="k", api_base="b", id="dep1")
    ctx = RoutingContext(model="m", messages=[])
    ctx.mark_attempt(dep)
    assert ctx.attempted_deployments == ["dep1"]

    dep2 = Deployment(model_name="m", api_key="k", api_base="b", id="dep2")
    ctx.mark_attempt(dep2)
    assert ctx.attempted_deployments == ["dep1", "dep2"]


def test_set_success():
    dep = Deployment(model_name="m", api_key="k", api_base="b", id="dep1")
    ctx = RoutingContext(model="m", messages=[])
    response = {"choices": [{"text": "ok"}]}
    ctx.set_success(dep, response)
    assert ctx.selected_deployment == dep
    assert ctx.response == response
    assert ctx.end_time is not None
    assert ctx.error is None


def test_set_failure():
    ctx = RoutingContext(model="m", messages=[])
    error = ValueError("test error")
    ctx.set_failure(error)
    assert ctx.error is error
    assert ctx.end_time is not None
    assert ctx.selected_deployment is None


def test_latency_no_end_time():
    ctx = RoutingContext(model="m", messages=[])
    assert ctx.latency == 0.0


def test_latency_after_success():
    dep = Deployment(model_name="m", api_key="k", api_base="b", id="dep1")
    ctx = RoutingContext(model="m", messages=[])
    ctx.set_success(dep, {})
    assert ctx.latency > 0.0


def test_latency_after_failure():
    ctx = RoutingContext(model="m", messages=[])
    ctx.set_failure(RuntimeError("fail"))
    assert ctx.latency > 0.0


def test_to_log_dict_no_attempt():
    ctx = RoutingContext(model="m", messages=[])
    log = ctx.to_log_dict()
    assert log["success"] is True
    assert log["latency"] == 0.0
    assert log["model"] == "m"
    assert log["selected_deployment"] is None


def test_to_log_dict_success():
    dep = Deployment(model_name="m", api_key="k", api_base="b", id="dep1")
    ctx = RoutingContext(model="m", messages=[])
    ctx.set_success(dep, {"ok": True})
    log = ctx.to_log_dict()
    assert log["success"] is True
    assert log["selected_deployment"] == "dep1"
    assert log["latency"] > 0.0


def test_to_log_dict_failure():
    ctx = RoutingContext(model="m", messages=[])
    ctx.set_failure(ValueError("fail"))
    log = ctx.to_log_dict()
    assert log["success"] is False
    assert log["latency"] > 0.0


def test_to_log_dict_keys_stable():
    """Keys in to_log_dict are stable across calls."""
    ctx = RoutingContext(model="m", messages=[])
    log = ctx.to_log_dict()
    expected_keys = {"model", "selected_deployment", "latency", "attempted", "success"}
    assert set(log.keys()) == expected_keys


def test_latency_uses_monotonic_clock(monkeypatch):
    """latency 由私有单调时钟字段测量（固定时钟下确定性断言，稳定拦截
    回退为 time.time() 或改变测量基准的回归）；start_time/end_time 保持
    墙钟 epoch 语义，显式传 start_time=time.time() 的旧调用方不受影响。"""
    import intelli_router.core.context as context_module
    perf_ticks = iter([12.0, 12.25])
    monkeypatch.setattr(context_module.time, "perf_counter", lambda: next(perf_ticks))
    monkeypatch.setattr(context_module.time, "time", lambda: 1000.0)

    # 显式传墙钟 start_time 的旧调用形态：latency 不受影响
    context = RoutingContext(model="m", messages=[], start_time=1000.0)
    assert context.start_time == 1000.0
    context.set_failure(RuntimeError("boom"))
    assert context.end_time == 1000.0  # end_time 保持墙钟语义
    assert context.latency == 0.25     # 延迟来自单调时钟（12.25 - 12.0）


def test_latency_is_zero_before_terminal_state():
    """set_success/set_failure 未调用时 latency 为 0.0（私有单调时钟
    字段未写入）。"""
    ctx = RoutingContext(model="m", messages=[])
    assert ctx.latency == 0.0
    assert ctx._end_perf is None
