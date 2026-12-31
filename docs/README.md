# Agent Protocol 文档

本文档汇总 Agent Protocol 各组件的入门、操作、参考与设计说明。中文为权威源，英文版本结构与内容对称。

各组件的快速开始与完整文档位于其组件目录内（见[组件清单参考](zh/reference/component-matrix.md)第 4 节）；本目录提供跨组件的选型指南、构建测试入口与生态级说明。

## 文档覆盖范围

- **Tutorial（教程）**：面向首次使用者，按组件完成一次可运行的验证；位于各组件 `docs/` 目录，见下方索引。
- **How-to（操作指南）**：解决跨组件任务，如组件选型、构建与测试。
- **Reference（参考）**：查询组件矩阵、语言平台要求与文档入口。
- **Explanation（解释）**：理解仓库定位、组件关系与关键设计决策。

## Tutorial

| 文档 | 说明 |
| --- | --- |
| [MCP C++ SDK 快速开始](../MCP/cpp-sdk/docs/quick-start_zh.md) | 构建 MCP C++ SDK，运行服务端与工具客户端示例，完成一次 `CallTool` 往返 |
| [A2A C++ SDK 快速开始](../A2A/cpp-sdk/docs/quick-start_zh.md) | 构建 A2A C++ SDK，运行 Hello World 与流式、持久化示例 |
| [A2X Registry 快速开始](../AgentRegistry/docs/quick-start_zh.md) | 启动 A2X Registry，完成「注册 → 查询 → 注销」闭环并启用语义搜索 |
| [OPA 消息收发](../OPA/OPA-relay/client/README.md) | 用两个终端验证消息投递，再用测试账号验证组织中心绑定 |
| [A4P Python SDK 快速开始](../A4P-python-sdk/docs/quick-start_zh.md) | 跑通 A4P 非交互式 Ed25519 授权全链路 |
| [A4P Java SDK 快速开始](../A4P-java-sdk/docs/quick-start_zh.md) | 构建测试 A4P Java SDK 并运行 `PaymentExample` 支付意图全生命周期 |
| [A4P ArkTS SDK 快速开始](../A4P-arkts-sdk/docs/quick-start_zh.md) | 构建 `a4p` HAR 库与端侧测试 HAP，了解设备测试路径 |
| [IntelliRouter 快速开始](../intelli_router/docs/quick-start_zh.md) | 安装 IntelliRouter，完成一次智能路由调用并体验策略演示 |

## How-to

| 文档 | 说明 |
| --- | --- |
| [choose-a-component](zh/how-to/choose-a-component.md) | 按接入需求与运行环境选择组件；两个「A4P」的区别与常见组合形态 |
| [build-and-test](zh/how-to/build-and-test.md) | 仓库级 CI 入口与各组件的构建 / 测试命令速查 |

## Reference

| 文档 | 说明 |
| --- | --- |
| [component-matrix](zh/reference/component-matrix.md) | 组件 × 语言 × 平台 × 依赖矩阵、版本与协议兼容、各组件文档入口 |

## Explanation

| 文档 | 说明 |
| --- | --- |
| [architecture](zh/explanation/architecture.md) | 仓库定位、组件关系、关键设计决策与非目标 |

## 组件文档

各组件的完整文档（API、协议、部署细节）位于其组件目录内，主要入口：

| 组件 | 主要文档 |
| --- | --- |
| MCP C++ SDK | [README](../MCP/cpp-sdk/README.md) · [API 文档](../MCP/cpp-sdk/docs/api/README.md) · [依赖说明](../MCP/cpp-sdk/docs/dependencies.md) |
| A2A C++ SDK | [README](../A2A/cpp-sdk/README.md) · [API 文档](../A2A/cpp-sdk/docs/api/README.md) · [依赖说明](../A2A/cpp-sdk/docs/dependencies.md) |
| A2X Registry | [README](../AgentRegistry/README.md) · [后端 API](../AgentRegistry/docs/backend_api.md) · [环境变量](../AgentRegistry/docs/environment.md) · [Python 客户端](../AgentRegistry/client/README.md) |
| OPA | [README](../OPA/README.md) · [协作客户端](../OPA/OPA-client/README.md) · [工作文件夹示例](../OPA/examples/README.md) · [组织中心设计](../OPA/OPA-center/docs/README.md) · [消息转发设计](../OPA/OPA-relay/docs/README.md) |
| A4P Python SDK | [README](../A4P-python-sdk/README.md) · [协议规范](../A4P-python-sdk/A4P_PROTOCOL.md) · [SDK 设计](../A4P-python-sdk/A4P_SDK_DESIGN.md) |
| A4P Java SDK | [README（中文）](../A4P-java-sdk/README_zh.md) · [API 参考（中文）](../A4P-java-sdk/docs/API_zh.md) · [规范化 JSON 与签名规则](../A4P-java-sdk/docs/serialization_and_signature_rules_zh.md) |
| A4P ArkTS SDK | [README（中文）](../A4P-arkts-sdk/README_zh.md) |
| IntelliRouter | [README](../intelli_router/README.md) · [API 参考](../intelli_router/API.md) |
| openjiuwen-e2a | [README](../e2a-python-sdk/README.md) |

完整清单（含各模块设计文档、测试说明与部署文档）见[组件清单参考](zh/reference/component-matrix.md)第 4 节。

## 英文文档

- [English documentation](README_EN.md)
- [Quick Start: MCP C++ SDK (EN)](../MCP/cpp-sdk/docs/quick-start.md)
- [Quick Start: A2A C++ SDK (EN)](../A2A/cpp-sdk/docs/quick-start.md)
- [Quick Start: A2X Registry (EN)](../AgentRegistry/docs/quick-start.md)
- [Quick Start: A4P Python SDK (EN)](../A4P-python-sdk/docs/quick-start.md)
- [Quick Start: A4P Java SDK (EN)](../A4P-java-sdk/docs/quick-start.md)
- [Quick Start: A4P ArkTS SDK (EN)](../A4P-arkts-sdk/docs/quick-start.md)
- [Quick Start: IntelliRouter (EN)](../intelli_router/docs/quick-start.md)
- [Choose a component (EN)](en/how-to/choose-a-component.md)
- [Build and test (EN)](en/how-to/build-and-test.md)
- [Component matrix (EN)](en/reference/component-matrix.md)
- [Architecture (EN)](en/explanation/architecture.md)

## 其他资料

- 可运行示例：各组件 `example(s)/` 目录（见各组件快速开始）
- 开源软件声明：[Third_Party_Open_Source_Software_Notice.txt](../Third_Party_Open_Source_Software_Notice.txt)
- 安全策略：[SECURITY.md](../SECURITY.md)

## 返回导航

- [项目首页](../README_zh.md)
- [English documentation](README_EN.md)
