---
title: 故障修复 B索引
author: sync_documents.py
generated: true
---

# 故障修复 B索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [A4P-python-sdk/src/a4p](#module-A4P-python-sdk-src-a4p) |
| [AgentRegistry/client](#module-AgentRegistry-client) |
| [intelli_router/intelli_router/provider](#module-intelli_router-intelli_router-provider) |

<a id="module-A4P-python-sdk-src-a4p"></a>

## A4P-python-sdk/src/a4p

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261204_1540_credential_registration_auth](A4P-python-sdk/B_20261204_1540_credential_registration_auth.md) | B | A4P HTTP 凭据注册绑定已认证用户 | Yukuan Jia | 无独立 D：落实 A4P 协议 §5.5 的部署层鉴权边界，以 HTTP 层的身份绑定修复既有注册入口。 |
| [B_20261204_1640_intent_pending_limits](A4P-python-sdk/B_20261204_1640_intent_pending_limits.md) | B | 限制 A4P Intent 待完成授权的容量与有效期 | Yukuan Jia | 无独立 D：在既有 Python SDK 授权流程中限制待完成状态的生命周期和容量。 |

<a id="module-AgentRegistry-client"></a>

## AgentRegistry/client

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261209_1606_client_shutdown_timeout](AgentRegistry/B_20261209_1606_client_shutdown_timeout.md) | B | Registry 客户端关闭请求使用调用级超时 | YiyangShao | 无独立 D：修复现有 shutdown 超时参数，接口依据为客户端 README 和同步方法文档。 |

<a id="module-intelli_router-intelli_router-provider"></a>

## intelli_router/intelli_router/provider

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261224_1142_gemini_usage_counts](intelli_router/B_20261224_1142_gemini_usage_counts.md) | B | Gemini 用量缺字段或分散上报时少计 token | dubin | 无独立 D：Gemini usageMetadata 到 OpenAI usage 的局部正确性修复，依据合并请求检视意见，不改变公开接口签名。 |
