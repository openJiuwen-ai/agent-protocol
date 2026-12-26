---
id: F_20261226_1541_a4p_intent_revoke_audit
title: A4P Python SDK Intent 授权撤销与审计
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [A4P-python-sdk/src/a4p]
files:
  - A4P-python-sdk/src/a4p/audit.py
  - A4P-python-sdk/src/a4p/errors.py
  - A4P-python-sdk/src/a4p/intent/usage_store.py
  - A4P-python-sdk/src/a4p/intent/service.py
  - A4P-python-sdk/src/a4p/server.py
  - A4P-python-sdk/src/a4p/http_server.py
  - A4P-python-sdk/src/a4p/client.py
  - A4P-python-sdk/src/a4p/__init__.py
  - A4P-python-sdk/tests/unit/test_intent_revocation_store.py
  - A4P-python-sdk/tests/integration/test_intent_revocation_audit.py
  - A4P-python-sdk/A4P_PROTOCOL.md
  - A4P-python-sdk/A4P_SDK_DESIGN.md
designs: []
design_note: 在现有 SQLiteIntentTokenUsageStore 与 IntentAuthorizationService 上增量扩展撤销表、撤销 API 与可选审计 sink，不改既有 wire 1.0 签名字段与默认行为。
---

# A4P Python SDK Intent 授权撤销与审计

## 关联依据

- 设计：无独立 D；依据 issue #165 与既有 Intent Token / usage store / HTTP server 结构。
- spec：更新 `A4P_PROTOCOL.md` 的 HTTP 端点与撤销/审计扩展说明、`A4P_SDK_DESIGN.md` 的接口与存储说明。
- 日期：2026-12-26。
- 实际实施范围：Intent token/mandate 撤销（SQLite 持久化、跨进程并发安全、验证前检查且不消耗额度）、`POST /a4p/v1/intent-tokens/revoke`（独立部署层认证回调）、`A4PServer`/`A4PClient` 方法、可选结构化审计 sink（内存/JSONL）覆盖 prepare/complete/verify/revoke。

## 实际实现与开发决策

- 撤销状态单独存表而非改现有 usage 表结构，避免迁移既有数据库；`BEGIN IMMEDIATE` 写事务与 `ON CONFLICT` 语义保证重复撤销幂等并保留首次撤销时间/原因。
- `revoke_token` 记录可选 `mandateId`；验证时同时匹配 token 级与 mandate 级撤销。消费事务内额外检查 token 级撤销作为纵深防御，返回 `(False, -1)`，服务层映射为 `TOKEN_REVOKED`。
- 未实现撤销方法的自定义 usage store 保持原有验证兼容，调用撤销 API 时返回 `INTENT_REVOCATION_UNSUPPORTED`（HTTP 501），不静默降级为不安全成功。
- 审计 sink 可选、默认关闭；`intent.verify` 只记录 `action` 与参数 SHA-256 摘要，不写完整参数与密钥。审计或撤销存储失败时 fail-closed 并返回明确错误码；验证通过但审计写入失败时，通过 SQLite `refund_consumption()` 在同一事务路径回滚已消费的执行额度，避免重试被误拒。
- 范围限定 Intent 授权；Operation 单次授权的撤销/审计不在本次范围，已在设计与 F 文档记录。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 定向撤销/审计用例 | Python 3.12 / pytest（venv） | `cd A4P-python-sdk && python -m pytest tests/unit/test_intent_revocation_store.py tests/integration/test_intent_revocation_audit.py -q` | 17 passed | 无 |
| 2026-12-26 A4P Python SDK 全量 | 同上 | `cd A4P-python-sdk && python -m pytest tests/ -q` | 429 passed, 2 skipped | 跳过项为既有依赖/平台用例 |

### 可见行为、副作用与证据有效范围

定向测试覆盖 token/mandate 撤销幂等与持久化、并发撤销、撤销后验证返回 `TOKEN_REVOKED` 且不消费执行额度、无撤销能力 store 的兼容与明确错误、审计事件序列与参数脱敏、JSONL sink 落盘、审计失败 fail-closed、verify 审计失败后额度补偿回滚，以及 HTTP 撤销端点鉴权/400/成功撤销链路。

## 验证结论

- 已证明范围：Issue #165 所述 Intent 撤销、审计事件、fail-closed 错误与 HTTP/SDK 接口均通过定向及全量测试。
- 未覆盖或未通过的承诺：Operation 授权撤销/审计不在范围内。
- 可支持的交付判断：满足 issue #165 验收范围。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| Operation 单次授权未接入审计/撤销 | 范围外，保持原有一次性授权语义 | 当前仅 Intent Token 支持撤销与审计事件 | 如需统一审计，可在 OperationAuthorizationService 复用 `A4PAuditSink` 增加事件并补测试 |
