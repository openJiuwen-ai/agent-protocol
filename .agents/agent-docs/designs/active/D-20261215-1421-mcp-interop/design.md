---
id: D-20261215-1421-mcp-interop
title: MCP 版本发现、旧版兼容与双向互通
slug: mcp-interop
status: approved
approved-date: 2026-12-15
stage: active
author: YiyangShao
author_email: shaoyiyang@huawei.com
reviewers: []
created: 2026-12-15
updated: 2026-12-15
domain: protocol
modules: [MCP/cpp-sdk]
tags: [mcp, interop]
scope: C++ 客户端和服务端的 Streamable HTTP 与 stdio 工具调用
plan: docs/maintainer-backlog.md 第 2 项
related: []
type: D
files: []
---

# MCP 版本发现、旧版兼容与双向互通

## 1. 设计定位

本次独立决策涉及如何引入新协议、如何识别旧端、何时可声明互通。建议现有客户端默认沿用旧流程，新调用者显式选择自动发现。服务端同时接收两类请求。

## 2. 背景与目标

基线 `43c8ed4` 的 `src/shared/common_type.h` 支持 `2025-03-26` 和 `2025-06-18`。前者是默认版本，后者是旧流程的最高版本。直接修改最高版本会让旧握手宣告尚未实现的行为。

目标是让两端完成发现或初始化、列举工具、调用工具和关闭连接。扩展能力仅按实际处理器声明。

## 3. 约束与待决问题

依据官方 schema/2026-07-28/schema.ts，工具互通目标锁定为 `2026-07-28`。每个请求携带版本和客户端能力，发现及列表响应声明私有缓存且立即过期。

## 4. 总体方案与取舍

默认自动探测会给已有对端增加一次往返，且部分旧端会直接断开。建议保留现有构造和初始化入口，新增可选策略，支持旧版、自动、强制新版。强制新版用于验证真实互通，禁用回退。评审重点是默认策略及自动模式允许回退的范围。

## 5. 详细设计

1. `shared/common_type.h` 分开维护旧握手支持集与新版请求版本集。`shared/jsonrpc.cpp` 负责发现消息编解码，复用现有请求 ID 与错误映射。
2. `client/client_session.cpp` 在自动模式首次调用前单次执行 `server/discover`，并发调用共享结果。按本地优先序选择共同版本。仅对规范允许且明确表示发现方法不存在的响应尝试一次旧握手。无交集、鉴权失败、超时、畸形响应直接返回错误。连接重建后重新发现。
3. 旧路径执行 `initialize`，校验返回版本后发送 `notifications/initialized`。`server/server_session.cpp` 保留旧状态机。新版发现从已注册能力构造响应，新版业务请求按自身版本校验后进入已有处理器。发现结果只用于客户端选择版本。
4. HTTP 两端在 `streamable_http_*_transport.cpp` 读写版本信息。stdio 从消息获取版本。传输层与消息层冲突时按核定规范拒绝，处理器调用计数为零。每个请求独立保存版本，避免并发串用。沿用现有鉴权、取消和超时机制。
5. 工具调用一旦发出，即使响应丢失也向上返回失败，禁止自动切换协议重放，避免重复执行。

## 6. 影响面与实施顺序

先完成旧版实测，再补共享编解码和双端状态机，随后接入两种传输。核对 agent-gateway 与 jiuwenswarm 的构造、初始化和版本读取调用点，编译已有示例，更新中英文使用说明及版本表。

## 7. 迁移

已有调用者沿用旧入口。试用方可按连接开启自动发现，回滚时重建连接并选择旧版。服务端保留旧会话的版本和生命周期，禁止通过新版请求修改旧会话。

## 8. 验证设计

| 客户端 → 服务端 | Streamable HTTP | stdio |
| --- | --- | --- |
| 官方 Python → C++ | 仓内 Python 客户端与 C++ 服务端 | Python 启动 C++ 子进程 |
| C++ → 官方 Python | C++ 工具客户端与仓内 Python 服务端 | C++ 启动 Python 子进程 |

每格按旧版和强制新版分别执行。先以 Python `mcp==1.12.4` 验证 `2025-06-18` HTTP 双向基线。新版选择明确支持目标规范的官方 SDK 并锁定依赖。若 SDK 缺失能力，记录阻塞，保留对应验收项。

每次记录提交、SDK 精确版本、命令、发现或握手结果、实际请求版本、工具名与参数、响应内容和退出状态。断言列表含预期工具、调用返回指定输入对应的结果、服务端仅执行一次、关闭后进程退出。新版需证明未走旧握手。

回归覆盖两个旧版、发现方法缺失、无交集、错误版本、并发混用、超时和断线。检查消息顺序、错误类别与调用次数。开启 `MCP_ENABLE_TESTS`、`MCP_ENABLE_STDIO`、`MCP_ENABLE_ST_TESTS` 运行 CTest，分列跳过与失败。

## 9. 风险

SDK 版本号无法证明线上协议版本。保留脱敏请求证据，区分发现阶段和工具调用阶段。stdio 日志走 stderr，避免污染消息流。

## 10. 评审记录

2026-12-15 用户同意进入设计阶段，随后确认评审通过，进入开发。

## 11. 参考与交接

复核入口为 [官方规范](https://modelcontextprotocol.io/specification/latest) 和 [官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk)。实施记录关联本设计 ID。
