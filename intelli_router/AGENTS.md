---
description: Project instructions for AI coding assistants in intelli_router.
---

# intelli_router

轻量 LLM 代理路由 SDK（包 `intelli-router`）。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- hatchling 构建；Python `>=3.9`；核心依赖仅 httpx。
- extras：test / metrics / bedrock，均为可选。
- pytest 配置内嵌 pyproject（asyncio_mode=auto）；无 lint 配置。

## Layout

- `intelli_router/core/`、`router/`、`strategy/`：路由核心与策略。
- `intelli_router/provider/`：LLM provider 适配。
- `intelli_router/health/`、`cache/`：健康检查与缓存。
- `intelli_router/observability/`、`parser/`、`utils/`：观测、解析与工具。
- `tests/test_*.py`：扁平按模块命名。

## Commands

- Setup: `uv sync`（或项目 `.venv` + `pip install -e ".[test]"`）
- Tests: `.venv/bin/python -m pytest tests/test_<module>.py`
- Build: `bash scripts/build.sh`（uv build）

## Boundaries

- 核心保持轻量：依赖仅 httpx；optional extras 不得因顶层 import 变成强制依赖。
- 公共接口以 `API.md` 与包导出为准；行为变化同步 API.md 与测试。
- 路由策略、健康状态与缓存是有状态边界；改并发/失效逻辑需覆盖重入与恢复用例。
- 不 import 仓内其它项目。

## Docs & Memory

- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `intelli_router/<path>`，
  spec 放 `specs/intelli_router/`，bugfix 放 `bugfix/intelli_router/`。