---
id: F_20261226_1722_a2x_search_cache_feedback
title: A2X Registry 搜索结果缓存与质量反馈闭环
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [AgentRegistry/a2x_registry]
files:
  - AgentRegistry/a2x_registry/backend/services/search_service.py
  - AgentRegistry/a2x_registry/backend/routers/search.py
  - AgentRegistry/a2x_registry/backend/schemas/models.py
  - AgentRegistry/a2x_registry/register/service.py
  - AgentRegistry/tests/query/test_search_cache_feedback.py
  - AgentRegistry/docs/backend_api.md
designs: []
design_note: 无独立设计；在既有 SearchService 与 search 路由上增加有界 TTL 响应缓存及 JSONL 反馈记录，不引入新依赖。
---

# A2X Registry 搜索结果缓存与质量反馈闭环

## 关联依据

- 需求：issue #172（第二批优化建议“搜索结果缓存与质量闭环”）。
- 既有实现：`SearchService`、`/api/search` 路由与 `RegistryService` 数据目录。
- 日期：2026-12-26。

## 实际实现与决策

- `SearchService.search(..., use_cache=True)` 增加有界 TTL 响应缓存：key 为 `(dataset, method, query, top_k, current_provider)`，返回深拷贝并标记 `stats.cache_hit`；默认 TTL 60s、最大 256 条，可通过 `A2X_REGISTRY_SEARCH_CACHE_TTL_SECONDS`（0 关闭）/ `A2X_REGISTRY_SEARCH_CACHE_MAX_ENTRIES` 调整；`/api/search` 支持 `bypass_cache=true`，WebSocket 流式不缓存。
- 失效策略：`invalidate_dataset`（构建/重建）、`purge_dataset`（删除）、`sync_vector` 变更、`reset_a2x`/provider 切换分别清理对应数据集或全部响应缓存；A2X 搜索在缓存命中前仍执行 `_check_taxonomy`，避免返回过时分类树结果。
- `/api/search/feedback` 通过 `SearchService.record_feedback` 追加写入 `<database_dir>/feedback/search_feedback.jsonl`，记录 query/dataset/method/top_k/selected/relevant ids/failed/comment/timestamp；校验 query/dataset 非空、top_k 正整数，截断 comment（4000）与 id 列表（200）及 query/dataset 长度。
- 无新增依赖；`RegistryService.feedback_dir()` 暴露固定数据目录。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 搜索缓存/反馈定向测试 | Python 3.12 / FastAPI TestClient / 复用 jiuwenswarm venv pytest | `PYTHONPATH=. python -m pytest tests/query/test_search_cache_feedback.py -q` | 9 passed | 未运行真实 LLM 搜索，缓存测试使用 fake searcher |
| 2026-12-26 搜索/构建相关测试 | 同上 | `PYTHONPATH=. python -m pytest tests/query/test_build.py tests/query/test_search.py -q` | 18 passed, 1 failed（`test_search_route_passes_gate_full` 因当前 venv 缺 [vector] 依赖，属环境既有跳过条件未生效） | 未运行全量 AgentRegistry 测试 |

### 可见行为、副作用与证据有效范围

相同请求首次 `cache_hit=false`、第二次 `cache_hit=true` 且底层 searcher 仅调用一次；query/top_k/dataset/provider 不同不误命中；`use_cache=False` 强制重算；TTL=0 禁用缓存；过期/失效后重新调用；反馈接口写入合法 JSONL 并截断超长 comment，非法输入返回 422。

## 验证结论

- 已证明范围：缓存命中/隔离/过期/禁用/失效、provider 重置、反馈落盘与输入边界。
- 未覆盖或未通过的承诺：未实现基于反馈的自动评测/rerank 闭环（仅提供反馈数据入口）；未运行全量 AgentRegistry 测试（当前 venv 缺 vector extras 导致 full_app 用例失败）。
- 可支持的交付判断：满足 issue #172 核心验收范围。
