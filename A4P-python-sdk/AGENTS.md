---
description: Project instructions for AI coding assistants in A4P-python-sdk.
---

# A4P-python-sdk

A4P 授权协议 Python SDK（包 `a4p`）：mandate/token 模型、Ed25519 与 WebAuthn 用户签名。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- 构建：hatchling；Python `>=3.10`；依赖 cryptography / webauthn / tzdata；有 `uv.lock`。
- 版本与依赖以 `pyproject.toml` 为准。

## Layout

- `src/a4p/operation/`：协议操作与请求构造。
- `src/a4p/intent/`：支付意图模型。
- `src/a4p/user_signature/`：Ed25519 / WebAuthn 签名。
- `tests/unit/`、`tests/integration/`、`tests/examples/`：分层测试，组织见 `tests/README.md`。

## Commands

- Setup: `uv sync`
- Unit tests: `.venv/bin/python -m pytest tests/unit`
- 定向：`.venv/bin/python -m pytest tests/<path>`（pytest 配置内嵌 pyproject，pythonpath=src）

## Boundaries

- wire 1.0、canonical JSON 与错误码与 A4P-java-sdk / A4P-arkts-sdk 共享；
  改序列化/签名规则需核对三语言实现与测试向量，不以本 SDK 通过推断其余一致。
- 协议事实以 `A4P_PROTOCOL.md` 为准，SDK 结构见 `A4P_SDK_DESIGN.md`；行为变化同步这两份文档。
- 密钥材料不落日志、不入示例明文；签名验证失败路径需有负向用例。
- 不 import 仓内其它项目；公共导出以 `src/a4p/__init__.py` 为准。

## Docs & Memory

- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `A4P-python-sdk/<path>`，
  spec 放 `specs/A4P-python-sdk/`，bugfix 放 `bugfix/A4P-python-sdk/`。