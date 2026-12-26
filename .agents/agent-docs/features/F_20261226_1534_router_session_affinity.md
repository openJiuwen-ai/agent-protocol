---
id: F_20261226_1534_router_session_affinity
title: IntelliRouter 通用会话亲和策略
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [intelli_router/intelli_router]
files:
  - intelli_router/intelli_router/strategy/base_strategy.py
  - intelli_router/intelli_router/strategy/session_affinity.py
  - intelli_router/intelli_router/strategy/token_aware.py
  - intelli_router/intelli_router/strategy/rate_limit_aware.py
  - intelli_router/intelli_router/strategy/lowest_latency.py
  - intelli_router/intelli_router/strategy/tag_based.py
  - intelli_router/intelli_router/strategy/tag_filtered.py
  - intelli_router/intelli_router/strategy/__init__.py
  - intelli_router/intelli_router/strategy/adaptive.py
  - intelli_router/tests/test_session_affinity_strategy.py
  - intelli_router/API.md
designs: []
design_note: 把 AdaptiveStrategy 既有会话亲和提取为共享 tracker 与可组合包装策略，行为与工厂接口均为增量兼容扩展。
---

# IntelliRouter 通用会话亲和策略

## 关联依据

- 设计：无独立 D；依据 issue #164 与现有 `AdaptiveStrategy`/`LocalRouterState.session_deployment_map` 实现。
- spec：无既有 spec；对外接口同步更新 `intelli_router/API.md`。
- 日期：2026-12-26。
- 实际实施范围：新增 `SessionAffinityTracker` 与 `SessionAffinityStrategy`；`AdaptiveStrategy` 委托共享 tracker 并保留 `_last_cleanup_time`/私有方法兼容；`create_strategy` 增加 `session_affinity`/`session_ttl`/`affinity_cleanup_interval`，对非 adaptive 内置策略提供包装；新增 `RoutingStrategy.should_skip_affinity()` 钩子，配额/限流/延迟感知策略可在亲和失效时释放旧映射。

## 实际实现与开发决策

- 包装策略先通过内部策略的 `filter_candidates`（默认返回全部，`tag-based`/`tag-filtered` 覆写）过滤候选，再在候选中查共享 state 的 session 映射：目标部署仍可用且内部策略的 `should_skip_affinity()` 未要求释放亲和时跳过内部策略；否则委托内部策略选择并刷新映射。`token-aware`/`rate-limit-aware` 在配额低于阈值且其他候选更充足时释放亲和，`lowest-latency` 在其他候选平均延迟更低时释放亲和，`tag-based`/`tag-filtered` 将询问转发给 fallback 策略。读取映射时立即检查 `session_ttl`，过期即删除并回退，不依赖 cleanup_interval。
- 包装策略透传内部策略 `strict_fallback_errors`/`fallback_to_first_on_empty_selection` 语义属性；`adaptive` 分支接收并应用 `session_ttl`/`affinity_cleanup_interval`。
- 无 `session_id` 时透明透传；`on_success`/`on_failure` 委托内部策略；`state` 未显式提供时复用内部策略 state，保证与 router 共享同一事实源。
- `adaptive` 已有内置会话亲和，工厂不再重复包装；`session_id` 继续保持路由内部参数，不进入上游请求体。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-28 定向用例 | Python 3.12 / pytest | `cd intelli_router && python -m pytest tests/test_session_affinity_strategy.py -q` | 13 passed | 无 |
| 2026-12-26 策略与路由回归 | 同上 | `cd intelli_router && python -m pytest tests/test_strategy_implementations.py tests/test_router_reliable_router.py -q` | 141 passed | 无 |
| 2026-12-28 intelli_router 全量 | 同上 | `cd intelli_router && python -m pytest tests/ -q` | 996 passed, 6 skipped | 跳过项为既有环境依赖测试 |

### 可见行为、副作用与证据有效范围

定向测试覆盖包装策略命中复用、目标不可用回退并刷新、TTL 过期（含默认清理间隔）、无 session 透传、回调委托、工厂包装、Adaptive 保持内置亲和并转发 TTL/清理间隔、tag-based 同会话切换 tags 不被旧亲和绕过、策略语义属性透传、token/RPM 配额耗尽与延迟劣化后亲和释放并刷新映射，以及 ReliableRouter + lowest-latency 组合下延迟变化会切换部署且 `session_id` 不透传上游。证据适用于本候选提交的 Python 环境。

## 验证结论

- 已证明范围：通用包装策略与工厂开关满足 issue #164 验收范围，既有 Adaptive 行为与全部现有测试不回归。
- 未覆盖或未通过的承诺：无。
- 可支持的交付判断：满足 issue #164。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| 无 | — | — | — |
