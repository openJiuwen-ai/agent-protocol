---
id: D-20261209-1803-a2a-list-tasks-interop
title: A2A ListTasks 补齐与双向互通验收
slug: a2a-list-tasks-interop
status: in-development
stage: active
author: YiyangShao
author_email: shaoyiyang@huawei.com
reviewers: [用户]
created: 2026-12-09
updated: 2026-12-09
approved-date: 2026-12-09
domain: protocol
modules: [A2A/cpp-sdk]
tags: [a2a, json-rpc, interop]
scope: A2A C++ SDK 的 HTTP JSON-RPC 绑定、任务查询与跨语言验收
plan: docs/maintainer-backlog.md 第 1 项
related: []
type: D
files: []
---

# A2A ListTasks 补齐与双向互通验收

## 1. 规范基线与差异

2026-12-09 查询官方发布记录，最新稳定规范为 v1.0.1，官方 Python SDK 为 v1.4.1，TypeScript SDK 为 v1.3.0。仓内检查基于本地 `upstream/develop` 的 `908fe95`，工作区 A2A 与该引用无差异。未找到已有的 ListTasks 设计，本稿新增独立决策。范围限于 HTTP JSON-RPC 及其 SSE 响应。

| 核对项 | 规范与仓内现状 | 计划 |
|---|---|---|
| 线协议版本 | 仓内默认 `1.0`，客户端发送 `A2A-Version`。检查未发现服务端在 HTTP 分发中处理该头。 | 使用 `1.0` 线版本。分别核对缺失、合法、格式错误及不支持版本的响应，按绑定规定补偏差。 |
| Agent Card 与操作 | 已有 well-known Card、`supportedInterfaces`、`SendMessage`、`SendStreamingMessage`、`GetTask`、`CancelTask` 和 `SubscribeToTask`。 | 实测 Card 发现、绑定选择、消息和任务操作。按各操作的参数、结果联合类型和错误码核对线格式。 |
| ListTasks | 官方定义该操作。仓内方法常量、请求响应编解码、客户端、服务端分发及存储查询均缺失。 | 贯通客户端与服务端，详细方案见下节。 |
| v1.0.1 媒体类型 | 发布说明中 `application/a2a+json` 的推荐针对 HTTP+JSON 绑定。仓内 JSON-RPC 使用 `application/json`，SSE 使用 `text/event-stream`。 | 按 JSON-RPC 小节核对请求和响应，联调记录实际媒体类型。 |
| v1.0.1 状态与错误 | `jsonrpc.h` 已序列化 `TASK_STATE_*`，包括 `TASK_STATE_AUTH_REQUIRED`。当前多个 JSON-RPC handler 把异常转为 internal error，调用上下文也以空指针传入。 | 对照 v1.0.1 错误定义及绑定映射，优先验收无效参数、未授权、任务不存在与内部故障的可区分输出。按场景分别处理确认的偏差。 |

规范依据见 [v1.0.1 发布记录](https://github.com/a2aproject/A2A/releases/tag/v1.0.1)、[固定版本规范](https://github.com/a2aproject/A2A/blob/v1.0.1/docs/specification.md) 与 [固定版本 proto](https://github.com/a2aproject/A2A/blob/v1.0.1/specification/a2a.proto)。仓内定位为 `src/shared/common_types.h`、`src/shared/jsonrpc.h`、`src/transport/http_server_transport.cpp` 和 `src/server/jsonrpc_handler.cpp`，均相对 `A2A/cpp-sdk/`。

## 2. ListTasks 方案

1. **线格式与入口。** 增加 `ListTasks` 方法、请求与结果类型以及严格 JSON 编解码。支持 `tenant`、`contextId`、`status`、`pageSize`、`pageToken`、`historyLength`、`statusTimestampAfter`、`includeArtifacts`。省略页大小时用 50，显式范围为 1 至 100。时间边界包含等于阈值，按解析后的时间比较。非法类型、范围、时间和游标走 JSON-RPC `Invalid params`。结果包含 `tasks`、`pageSize`、`totalSize` 和 `nextPageToken`，末页令牌为空字符串。默认完全省略 `artifacts`，显式要求时返回实际数组，包括空数组。历史按请求上限投影，投影只处理返回副本。
2. **服务端与可见性。** 接入 `HttpServerTransport → JSONRPCHandler → DefaultRequestHandler → 任务查询后端`，复用现有配置注入路径，把经认证的调用者上下文传到查询后端。请求的 `tenant` 只用于路由匹配，授权依据来自服务端。先做可见性过滤，再筛选、计数和分页，`totalSize` 只统计授权范围内匹配条件的任务。显式单租户公开配置才允许列出该公开作用域的任务。缺少可信作用域时拒绝枚举。验收包含两个调用者、两个租户和游标跨主体重用，返回体、总数和令牌都不能暴露其他任务。
3. **存储与分页。** 建议增加独立的可选查询接口，由默认 `InMemoryTaskStore` 和有查询能力的自定义存储实现。`TaskStore` 现有 Save/Get/Delete 子类继续可用；缺少查询实现时返回规范对应的不支持错误，由开发前的错误映射核对确定具体码。此方案避免给现有公共基类增加纯虚函数或用执行态 `TaskManager` 枚举遗漏历史任务。内存实现读取一致的任务快照，先按状态更新时间降序，再用任务 ID 作为稳定的并列键，按末项键续页。游标不透明，校验调用者作用域、租户和查询条件。固定数据集跨页无重漏，变化中的数据以每次查询所见为准，除非评审决定引入跨页快照。为新建和状态更新补齐可靠的状态时间来源，并为原有无时间戳任务明确排序和时间筛选行为。读取快照须核对当前 Get 返回共享任务指针的写入路径，避免与状态更新并发读写同一对象。
4. **客户端。** 接入公开类型、`DefaultClient`、JSON-RPC 传输的请求发起和结果分派，复用 `GetTask` 的异步完成与错误传递路径。采用可选扩展接口或有默认行为的新增入口，选择前确认现有自定义客户端与传输子类的源码兼容要求，以及是否必须保留已编译二进制的 ABI。后续同步 C++ API、协议映射与错误文档。

验收覆盖空列表、默认字段与显式边界、合并筛选、状态时间等值、同时间多页、末页、错误游标、总数、历史和产物投影、自定义存储能力缺失，以及旧的 GetTask、CancelTask 和 SSE 回归。先确定调用者如何绑定到任务视图和旧任务归属，再确认客户端公开入口与 ABI 约束。

## 3. 官方 SDK 双向验收

| 组合 | 客户端 | 服务端 |
|---|---|---|
| Python → C++ | 官方 `a2a-sdk==1.4.1` | 仓内 C++ 候选 |
| C++ → Python | 仓内 C++ 候选 | 官方 `a2a-sdk==1.4.1` |
| TypeScript → C++ | 官方 `@a2a-js/sdk@1.3.0` | 仓内 C++ 候选 |
| C++ → TypeScript | 仓内 C++ 候选 | 官方 `@a2a-js/sdk@1.3.0` |

使用 Linux CI 或 Linux 容器，记录镜像、编译器、CMake、Python、Node、SDK 锁定版本和候选 SHA。先运行 C++ 现有单测及双端基线，再用候选重跑同样场景。四组都显式选 HTTP JSON-RPC 和 `1.0`，使用本地回环服务和确定性的测试 executor。官方服务端按其 SDK 的任务存储接口配置可分页的测试任务。记录启动与测试命令、退出码、失败场景及脱敏线报文。

| 场景 | 每组通过条件 |
|---|---|
| Discovery | 由 well-known 路径发现 Card，从 `supportedInterfaces` 选中 1.0 JSON-RPC，实际调用 Card 所声明的端点。 |
| SendMessage 与 GetTask | 创建有确定 ID 和上下文的任务，核对两个 SDK 看到的状态、消息和产物，并通过任务 ID 读回结果。 |
| SSE | 处理初始 Task、状态或产物增量与终态，校验任务关联和分片文字。用可控挂起任务验收 `SubscribeToTask` 和流关闭。 |
| ListTasks | 用实际发送创建多个任务，跨页核对筛选、排序、总数和末页令牌，并分别验证默认投影与显式产物。 |
| CancelTask 与错误 | 对尚未完成的任务取消后读回取消态。未知任务和无效分页参数返回相应协议错误。权限隔离场景额外在 C++ 服务端自动化中验证。 |

以真实 SDK 调用和双端断言作为通过依据。若固定版本缺少某个公开辅助方法，记录实际 SDK 限制，用独立线协议测试定位服务端行为，并将该 SDK 场景单列为未覆盖。参考 [Python SDK v1.4.1](https://github.com/a2aproject/a2a-python/tree/v1.4.1) 与 [TypeScript SDK v1.3.0](https://github.com/a2aproject/a2a-js/tree/v1.3.0)。

## 4. 评审和交接

2026-12-09，用户确认方案与四组互通验收计划，评审通过。
