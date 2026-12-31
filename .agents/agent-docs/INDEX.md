---
title: D/F/B/S 文档总索引
author: sync_documents.py
generated: true
---

# D/F/B/S 文档总索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [A2A/cpp-sdk](#module-A2A-cpp-sdk) |
| [A4P-python-sdk/src/a4p](#module-A4P-python-sdk-src-a4p) |
| [AgentRegistry/client](#module-AgentRegistry-client) |
| [MCP/cpp-sdk](#module-MCP-cpp-sdk) |
| [OPA/OPA-center](#module-OPA-OPA-center) |
| [OPA/OPA-client](#module-OPA-OPA-client) |
| [OPA/OPA-relay](#module-OPA-OPA-relay) |
| [OPA/examples](#module-OPA-examples) |
| [未分类](#module-unclassified) |

<a id="module-A2A-cpp-sdk"></a>

## A2A/cpp-sdk

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261209-1803-a2a-list-tasks-interop](designs/active/D-20261209-1803-a2a-list-tasks-interop/design.md) | D | A2A ListTasks 补齐与双向互通验收 | YiyangShao | — |
| [D-20261215-1705-a2a-sqlite-task-store](designs/active/D-20261215-1705-a2a-sqlite-task-store/design.md) | D | A2A 可选 SQLite 任务存储 | YiyangShao | — |
| [F_20261209_1855_a2a_list_tasks](features/F_20261209_1855_a2a_list_tasks.md) | F | A2A ListTasks 开发记录 | YiyangShao | [D-20261209-1803-a2a-list-tasks-interop](designs/active/D-20261209-1803-a2a-list-tasks-interop/design.md) |
| [F_20261215_1731_a2a_sqlite](features/F_20261215_1731_a2a_sqlite.md) | F | A2A SQLite 任务存储 | YiyangShao | [D-20261215-1705-a2a-sqlite-task-store](designs/active/D-20261215-1705-a2a-sqlite-task-store/design.md) |
| [S_01_list_tasks](specs/A2A/S_01_list_tasks.md) | S | A2A ListTasks 契约 | YiyangShao | — |

<a id="module-A4P-python-sdk-src-a4p"></a>

## A4P-python-sdk/src/a4p

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261204_1540_credential_registration_auth](bugfix/A4P-python-sdk/B_20261204_1540_credential_registration_auth.md) | B | A4P HTTP 凭据注册绑定已认证用户 | Yukuan Jia | 无独立 D：落实 A4P 协议 §5.5 的部署层鉴权边界，以 HTTP 层的身份绑定修复既有注册入口。 |
| [B_20261204_1640_intent_pending_limits](bugfix/A4P-python-sdk/B_20261204_1640_intent_pending_limits.md) | B | 限制 A4P Intent 待完成授权的容量与有效期 | Yukuan Jia | 无独立 D：在既有 Python SDK 授权流程中限制待完成状态的生命周期和容量。 |

<a id="module-AgentRegistry-client"></a>

## AgentRegistry/client

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261209_1606_client_shutdown_timeout](bugfix/AgentRegistry/B_20261209_1606_client_shutdown_timeout.md) | B | Registry 客户端关闭请求使用调用级超时 | YiyangShao | 无独立 D：修复现有 shutdown 超时参数，接口依据为客户端 README 和同步方法文档。 |

<a id="module-MCP-cpp-sdk"></a>

## MCP/cpp-sdk

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261215-1421-mcp-interop](designs/active/D-20261215-1421-mcp-interop/design.md) | D | MCP 版本发现、旧版兼容与双向互通 | YiyangShao | — |
| [F_20261215_1558_mcp_interop](features/F_20261215_1558_mcp_interop.md) | F | MCP 工具发现与双向互通 | YiyangShao | [D-20261215-1421-mcp-interop](designs/active/D-20261215-1421-mcp-interop/design.md) |

<a id="module-OPA-OPA-center"></a>

## OPA/OPA-center

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261226_1152_opa_center_relay](features/F_20261226_1152_opa_center_relay.md) | F | OPA 组织中心和消息转发站迁移 | WeiZheng96 | 无独立 D：迁入两个已有组件，沿用各自的接口与设计，无独立设计提案。 |

<a id="module-OPA-OPA-client"></a>

## OPA/OPA-client

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261231_1514_opa-client-migration](features/F_20261231_1514_opa-client-migration.md) | F | OPA Client 及个人工作文件夹示例迁移 | ZhangRan-Zora | 无独立 D：按已确认的迁移范围复用既有实现，保留六种工具的调用契约。 |

<a id="module-OPA-OPA-relay"></a>

## OPA/OPA-relay

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261226_1152_opa_center_relay](features/F_20261226_1152_opa_center_relay.md) | F | OPA 组织中心和消息转发站迁移 | WeiZheng96 | 无独立 D：迁入两个已有组件，沿用各自的接口与设计，无独立设计提案。 |

<a id="module-OPA-examples"></a>

## OPA/examples

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261231_1514_opa-client-migration](features/F_20261231_1514_opa-client-migration.md) | F | OPA Client 及个人工作文件夹示例迁移 | ZhangRan-Zora | 无独立 D：按已确认的迁移范围复用既有实现，保留六种工具的调用契约。 |

<a id="module-unclassified"></a>

## 未分类

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [README](designs/README.md) | D | 设计资产 | 待确认 | — |
| [REGISTRY](designs/REGISTRY.md) | D | 历史设计编号台账（REGISTRY） | 待确认 | — |
