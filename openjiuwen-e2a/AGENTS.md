---
description: Project instructions for AI coding assistants in openjiuwen-e2a.
---

# openjiuwen-e2a

E2A 信封协议共享数据包：发行名 `openjiuwen-e2a`，导入名 `e2a`，
是 jiuwenswarm 与 agent-gateway 之间的协议数据契约。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- setuptools 构建；Python `>=3.11,<3.14`；**零运行时依赖（纯标准库）**。
- dev 依赖 pytest>=8.3.5；使用项目 `.venv`，无 uv.lock、无 lint 配置。

## Layout

- `e2a/`：扁平协议模块（models、wire_codec、adapters、auth、constants 等）。
- `e2a/acp/`：ACP 协议与会话更新（protocol、session_updates）。
- `e2a/sdk/`：application_plugin。
- `tests/test_*.py`：扁平测试。

## Commands

- Tests: `.venv/bin/python -m pytest tests/test_<module>.py`

## Boundaries

- **保持零运行时依赖**：不引入第三方运行时依赖；新能力优先标准库实现。
- wire 兼容是核心契约：新增字段/枚举核对 `wire_codec` 编解码往返、旧数据读者与默认值语义；
  破坏兼容需明确决策与下游迁移安排。
- 下游 agent-gateway / jiuwenswarm 以 git+rev 引用本包：改公共契约需核对下游消费与兼容，
  feature 记录实际验证的下游版本。
- 公共导出以 `e2a/__init__.py` 为准。
- 不 import 仓内其它项目。

## Docs & Memory

- 协议说明见 `README.md`；行为变化同步 README 与测试。
- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `openjiuwen-e2a/<path>`，
  spec 放 `specs/openjiuwen-e2a/`，bugfix 放 `bugfix/openjiuwen-e2a/`。