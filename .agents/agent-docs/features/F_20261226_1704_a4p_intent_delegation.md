---
id: F_20261226_1704_a4p_intent_delegation
title: A4P Python SDK Intent Token 委托与 scope 衰减
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [A4P-python-sdk]
files:
  - A4P-python-sdk/src/a4p/intent/token.py
  - A4P-python-sdk/src/a4p/intent/__init__.py
  - A4P-python-sdk/src/a4p/__init__.py
  - A4P-python-sdk/src/a4p/server.py
  - A4P-python-sdk/src/a4p/http_server.py
  - A4P-python-sdk/tests/unit/test_intent_token_delegation.py
  - A4P-python-sdk/A4P_PROTOCOL.md
  - A4P-python-sdk/A4P_SDK_DESIGN.md
designs: []
design_note: 无独立设计；在现有 Intent Token 签名载荷上以可选 parentTokenId 扩展委托链，保持旧 Token 签名兼容。
---

# A4P Python SDK Intent Token 委托与 scope 衰减

## 关联依据

- 需求：issue #168（第二批优化建议“委托与 scope 衰减”）。
- 既有实现：`a4p/intent/token.py`、`a4p/intent/scope.py`、`A4PServer` 与 HTTP 服务。
- 日期：2026-12-26。

## 实际实现与决策

- 抽取 `_verify_token_core()` 校验父/子 Token 的类型、算法、keyId、`parentTokenId` 类型、签名与有效期，保持原有错误信息顺序；旧 Token 缺少 `parentTokenId` 时不改变签名载荷与行为。
- 新增 `derive_intent_token(parent_token, actions=..., execution_policy=..., expire_at=..., validity_seconds=...)`：
  - 派生动作必须存在于父 Token 动作集合；父参数字段全部保留且值只能等价或收紧（支持父 glob 收紧为具体值）；父不允许额外参数时子不得放开；`allowExtraParams` 只能由 true 收紧到 false/true 不变。
  - `maxExecutions` 在父有限制时必须 `<=` 父上限；父无限制时允许新增正整数上限。
  - `expireAt`/`validitySeconds` 计算出的到期时间不得晚于父 Token，二者不能同时提供。
  - 子 Token 使用新 `tokenId/nonce`，继承 `mandateId/subject/user`，签名载荷新增可选 `parentTokenId`。
- `verify_intent_token()` 新增可选 `expected_parent_token_id` 校验；不传时保持旧验证接口兼容。
- 暴露 `a4p.derive_intent_token`、`A4PServer.derive_intent_token()` 与 HTTP `/a4p/v1/intent-tokens/derive`；同步 A4P_PROTOCOL 与 A4P_SDK_DESIGN。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 委托定向单测 | Python 3.12 / /tmp/opencode/a4p-venv / pytest | `PYTHONPATH=src python -m pytest tests/unit/test_intent_token_delegation.py tests/unit/test_intent_token_security.py tests/unit/test_intent_token_usage_expiry.py -q` | 32 passed | 未做 Java/ArkTS 同步实现（该建议仅针对 Python SDK 委托能力） |

### 可见行为、副作用与证据有效范围

合法子 Token 可验证并携带 `parentTokenId`；`expected_parent_token_id` 不匹配拒绝；新增/放宽动作、缺少父约束键、把父 glob 放宽为 `*`/更宽通配、放开 `allowExtraParams`、提高 `maxExecutions`、延后 `expireAt` 或令父 Token 篡改/过期均抛出 `ValueError` 不生成 Token。旧 Intent Token 安全与 usage/expiry 测试保持通过。

## 验证结论

- 已证明范围：Token 派生衰减规则、签名绑定、旧 Token 验证兼容、服务端派生入口。
- 未覆盖或未通过的承诺：跨进程父/子额度联动扣减未实现，子 Token 额度独立计数且上限不超过父 Token（已在 issue 评审中记录）；已按 AI 评审修复参数键放宽（父 allowExtraParams=false 时禁止子新增键）、`validitySeconds` 超大值先比较后格式化并返回 ValueError、空白 `expected_parent_token_id` fail-closed。
- 可支持的交付判断：满足 issue #168 主要验收范围。
