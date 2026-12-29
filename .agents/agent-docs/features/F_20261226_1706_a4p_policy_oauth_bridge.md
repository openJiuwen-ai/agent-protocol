---
id: F_20261226_1706_a4p_policy_oauth_bridge
title: A4P Python SDK 策略钩子与 OAuth/OIDC 桥接
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [A4P-python-sdk]
files:
  - A4P-python-sdk/src/a4p/policy.py
  - A4P-python-sdk/src/a4p/integrations/oauth_introspection.py
  - A4P-python-sdk/src/a4p/integrations/__init__.py
  - A4P-python-sdk/src/a4p/server.py
  - A4P-python-sdk/src/a4p/intent/service.py
  - A4P-python-sdk/src/a4p/operation/service.py
  - A4P-python-sdk/src/a4p/__init__.py
  - A4P-python-sdk/tests/unit/test_policy_and_oauth_bridge.py
  - A4P-python-sdk/README.md
  - A4P-python-sdk/A4P_SDK_DESIGN.md
designs: []
design_note: 无独立设计；在现有 prepare/complete 流程前插入可选策略回调，并用标准库提供 RFC 7662 introspection 认证适配器。
---

# A4P Python SDK 策略钩子与 OAuth/OIDC 桥接

## 关联依据

- 需求：issue #169（第二批优化建议“策略钩子与 OAuth 桥接”）。
- 既有实现：Intent/Operation 授权服务、A4PServer、A4PHTTPServer.authenticate_registration。
- 日期：2026-12-26。

## 实际实现与决策

- 新增 `a4p/policy.py`：`PolicyEvaluationContext`、`PolicyDecision`、`PolicyEvaluator`、`normalize_policy_decision`、`evaluate_policy`；支持 bool、dataclass 与 mapping 返回值，映射支持 `requireConfirmation`/`require_confirmation`。拒绝映射为 `POLICY_DENIED`，升级确认映射为 `POLICY_CONFIRMATION_REQUIRED`，异常 fail-closed 为 `POLICY_EVALUATOR_ERROR`。
- `A4PServer` 与 Intent/Operation 服务新增可选 `policy_evaluator`；intent prepare 在创建 mandate/pending 前评估，complete 在验签通过后、摘 pending/签发 token 前评估（拒绝保留 pending）；operation prepare 在创建 mandate 前评估，complete 在验签通过后、摘 pending 前评估（拒绝保留 pending）。
- 新增 `a4p.integrations.oauth_introspection.OAuthIntrospectionAuthenticator`：标准库 POST `token`/`token_type_hint=access_token` 至 RFC 7662 introspection 端点，可选 Basic 客户端认证，校验 active/scope/aud/user_id_claim；仅允许 HTTPS 或显式放行的回环 HTTP；网络/解析异常 fail-closed。
- 不引入新强制依赖；现有接口保持兼容。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 策略与 introspection 定向单测 | Python 3.12 / /tmp/opencode/a4p-venv / pytest | `PYTHONPATH=src python -m pytest tests/unit/test_policy_and_oauth_bridge.py -q` | 12 passed | introspection 使用 monkeypatch 模拟 urlopen，未启动真实 OIDC 服务 |
| 2026-12-26 A4P Python 单元与集成测试 | 同上 | `PYTHONPATH=src python -m pytest tests/unit tests/integration -q` | 421 passed, 1 skipped | 未运行 examples 及 Java/ArkTS SDK |

### 可见行为、副作用与证据有效范围

策略允许时 prepare/complete 正常；拒绝时 intent prepare 不写 pending、operation prepare 不写 pending、complete 拒绝保留 pending 且解除原因后可重试成功；策略回调抛出异常返回 `POLICY_EVALUATOR_ERROR` 且不授权。OAuth introspection 适配器对 active+scope+aud 匹配 token 返回 sub，inactive/scope 不足/aud 不匹配/空 sub/非 Bearer/网络失败均返回 None；请求携带 Basic 认证头和表单 token，Http URL 仅回环且显式放行可用。

## 验证结论

- 已证明范围：prepare/complete 策略拒绝、升级确认、异常 fail-closed、pending 保留语义、RFC 7662 认证适配器主要行为。
- 未覆盖或未通过的承诺：未实现策略结果缓存/外部 OPA/Cedar 客户端；未起真实 introspection 服务做端到端 TLS 测试。已按 AI 评审修复：complete 阶段策略前移到验签之前（避免 WebAuthn signCount 被拒绝请求消耗）、intent/operation complete 统一使用 prepare 阶段 strip 后的 agent_id/user_id、策略上下文传入 deepcopy、introspection opener 禁用重定向并拒绝字符串 scopes 被拆字符。
- 可支持的交付判断：满足 issue #169 主要验收范围。
