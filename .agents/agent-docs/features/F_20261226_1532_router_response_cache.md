---
id: F_20261226_1532_router_response_cache
title: IntelliRouter 接入 completion 响应缓存
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [intelli_router/intelli_router]
files:
  - intelli_router/intelli_router/router/base_router.py
  - intelli_router/intelli_router/router/reliable_router.py
  - intelli_router/tests/test_router_response_cache.py
  - intelli_router/API.md
designs: []
design_note: 既有 LocalCache 已存在但未接入请求路径；本次仅打通现有缓存实例与 BaseRouter/ReliableRouter completion 路径，不新增协议或依赖。
---

# IntelliRouter 接入 completion 响应缓存

## 关联依据

- 设计：无独立 D；依据 issue #163 与既有 `LocalCache`/`BaseRouter.cache` 接口。
- spec：无既有 spec；对外行为同步更新 `intelli_router/API.md`。
- 日期：2026-12-26。
- 实际实施范围：非流式 `BaseRouter.completion`（`ReliableRouter` 复用）支持按部署与变换后请求体生成 SHA-256 缓存键读写 `LocalCache`；新增 `enable_cache`（默认 False 保持兼容）、单次 `use_cache`/`cache_ttl`、`cache_stats` 统计；响应深拷贝返回；流式接口保持不缓存。

## 实际实现与开发决策

- 缓存键基于 `deployment.id`、`deployment.provider` 与适配器转换后的完整请求体（`json.dumps(sort_keys=True)` 后 SHA-256），确保模型/消息/tools/温度等任一变化均不误命中，并按部署隔离。
- 默认关闭缓存以保持现有调用方的语义与测试不变；`enable_cache=True` 或单次 `use_cache=True` 启用。`use_cache=False` 可绕过读写。
- 命中返回 `copy.deepcopy`，避免调用方修改缓存对象；仅成功响应写入缓存。
- `cache_stats` 提供累计 `hits`/`misses`/`size`；`_cache_outcome` 内部回传命中信息，`ReliableRouter` 在缓存命中时不调用 `state.on_success`（不写入近 0 延迟/重复累加 token），事件 extra 标记 `cache_hit: true` 且 token 计为 0。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 定向缓存用例 | Python 3.12 / httpx / pytest | `cd intelli_router && python -m pytest tests/test_router_response_cache.py -q` | 通过 10 项 | 无 |
| 2026-12-26 intelli_router 全量 | 同上 | `cd intelli_router && python -m pytest tests/ -q` | 993 passed, 6 skipped | 跳过项为既有环境依赖测试，非本次改动 |

### 可见行为、副作用与证据有效范围

定向测试覆盖命中跳过上游、消息/参数/tools/model 变化不误命中、默认关闭与单次 bypass、TTL 过期、缓存响应深拷贝、按部署隔离、统计计数、LRU 淘汰、单次 use_cache=True/cache_ttl 覆盖、缓存命中不更新 state 指标且事件区分 cache_hit、并发 invoke 与 close 后缓存读取安全。证据适用于本候选提交的 Python 环境；未覆盖流式缓存（明确不纳入）。

## 验证结论

- 已证明范围：非流式 completion 在启用缓存时命中不触发上游请求，请求参数隔离、TTL、绕过与统计均符合预期。
- 未覆盖或未通过的承诺：无。
- 可支持的交付判断：满足 issue #163 验收范围；流式缓存为范围外。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| 无 | — | — | — |
