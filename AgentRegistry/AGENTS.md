---
description: Project instructions for AI coding assistants in AgentRegistry.
---

# AgentRegistry

A2X 注册中心服务（包 `a2x-registry`）：FastAPI 注册中心 + A2X 层次目录 LLM 搜索。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- setuptools 构建，动态版本取 `a2x_registry.__version__`；Python `>=3.10`。
- extras：vector / evaluation / full / dev；6 个 CLI 入口（a2x-registry 等）。
- `client/` 是独立子包 `a2x-registry-client`（仅 httpx），独立发布，不与服务端混用依赖。
- `ui/`：前端与 launcher.py。
- 无 uv.lock、无 pytest.ini、无 lint 配置；使用项目 `.venv`（缺失时创建 venv 并 `pip install -e ".[dev]"`）。

## Layout

- `a2x_registry/backend/`：routers / services / schemas，HTTP API 层。
- `a2x_registry/a2x/`、`vector/`、`traditional/`：A2X 层次目录与检索实现。
- `a2x_registry/auth/`、`register/`、`cluster/`、`heartbeat/`、`instance/`、`image/`：
  鉴权、注册、集群、心跳、实例与镜像域。
- `a2x_registry/common/`：公共工具。
- `tests/`：按功能域分目录（auth/backend/cluster/register/reserve/e2e 等），conftest.py 共享 fixture。

## Commands

- Tests: `.venv/bin/python -m pytest tests/<domain>`（定向优先，不默认全量）

## 测试材料

- `docs/testing/curl_test_cases.md`：基于 OpenAPI 的 curl 用例与 sqlite3 落库验证。
- 接口文档见 `docs/backend_api.md` 与各模块 design.md；接口变化同步文档与用例。

## Boundaries

- 鉴权、心跳、实例状态与集群边界是服务端契约；改状态机需核对恢复与重放路径。
- optional extras（vector/evaluation）不得因顶层 import 变成基础安装强制依赖。
- 不 import 仓内其它项目；client 子包保持仅 httpx 依赖。

## Docs & Memory

- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `AgentRegistry/<path>`，
  spec 放 `specs/AgentRegistry/`，bugfix 放 `bugfix/AgentRegistry/`。