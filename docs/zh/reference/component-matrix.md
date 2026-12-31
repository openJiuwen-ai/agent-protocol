# 组件清单参考

本文以矩阵形式汇总 agent-protocol 的组件：目录、语言与交付形态、支持平台、关键前置与运行入口。各组件的完整文档入口见文末。

## 1. 组件矩阵

| 组件 | 目录 | 语言 / 交付形态 | 平台 | 关键前置 | 主要入口 |
| --- | --- | --- | --- | --- | --- |
| MCP C++ SDK | `MCP/cpp-sdk` | C++17，动态库（`libmcp.so`） | Linux（主要）、macOS | CMake ≥ 3.15、OpenSSL、libcurl、libevent、nlohmann_json | `McpClientFactory` / `McpServerFactory`；Streamable HTTP 与 stdio 传输 |
| A2A C++ SDK | `A2A/cpp-sdk` | C++17，动态库（`liba2a.so`） | Linux（glibc / musl，主要）、macOS | CMake ≥ 3.15、OpenSSL、libcurl、libevent、nlohmann_json | `ClientFactory::Create` / `HttpServerBuilder` + `AgentExecutor`；HTTP + JSON-RPC |
| A2X Registry | `AgentRegistry` | Python ≥ 3.10，FastAPI 服务 + Python 客户端 + Web UI | 跨平台 | LLM 配置仅搜索需要；向量检索需 `[vector]` 附加 | `a2x-registry` 命令 / `A2XRegistryClient` |
| OPA | `OPA` | Rust 服务与 Nginx 站点 | Linux x86_64 | Rust ≥ 1.91、musl、Nginx 与 Nchan | `OPA-center/` 和 `OPA-relay/` |
| OPA Client | `OPA/OPA-client` | Python ≥ 3.11，Worker 和 Gateway 插件 | 随宿主 | JiuwenSwarm、Gateway、OPA Service 和通信包 | `common/`、`worker/`、`gateway/` |
| A4P Python SDK | `A4P-python-sdk` | Python ≥ 3.10，库（`a4p`） | 跨平台 | `cryptography`、`webauthn`（随 `uv sync` 安装） | `A4PServer` / `A4PClient` / `A4PHTTPServer` |
| A4P Java SDK | `A4P-java-sdk` | Java 17，Maven 构件（`io.openjiuwen:a4p-java-sdk`） | JVM | JDK ≥ 17、Maven ≥ 3.9 | `A4p` 静态门面；`Signer` / `SignatureVerifier` 注入 |
| A4P ArkTS SDK | `A4P-arkts-sdk` | ArkTS，HAR 库（模块名 `a4p`） | HarmonyOS（API 12） | DevEco Studio 5.0+、ohpm、hvigorw、Bash | `A4p` / `A4pCodec` 命名空间；`Index.ets` 单一导出入口 |
| IntelliRouter | `intelli_router` | Python ≥ 3.9，库（`intelli-router`，仅依赖 httpx） | 跨平台 | 无 | `ReliableRouter` / `Deployment`；可选 Prometheus、Bedrock 附加 |
| openjiuwen-e2a | `openjiuwen-e2a` | Python ≥ 3.11，纯数据结构包（`e2a`，零依赖） | 跨平台 | 无 | `E2AEnvelope` / `E2AResponse` 及 ACP / A2A 适配器 |

> `openjiuwen-e2a` 是 E2A 协议的共享数据结构包，供 jiuwenswarm 与 agent-gateway 两个仓库消费（以 git 子目录 + commit 钉住），不属于根 README 列出的八个对外组件；其行为契约见 agent-gateway 仓库的 E2A 协议文档。

## 2. 版本与协议兼容

| 组件 | SDK / 构件版本 | 协议 / 报文版本 | 兼容性说明 |
| --- | --- | --- | --- |
| A4P Java SDK | 0.3.0 | 支付意图协议 1.0 | 与 ArkTS SDK 共享错误码表与报文字段名；`4003` 错误码为对齐保留（双方均不返回，周期额度用 `4004`） |
| A4P ArkTS SDK | HAR 1.0.0 | 支付意图协议 1.0 | 协议兼容性由报文 `version` 字段治理，与 HAR 版本无关；Java SDK 由本 SDK 移植而来 |
| A4P Python SDK | 0.2.0 | Operation / Intent Mandate | 每个服务端实例固定一种用户签名方式（`ed25519` 或 `webauthn`） |
| A2X Registry | 0.2.0 | — | 与 agent-protocol 发布线对齐（更早的 0.3.x 编号早于对齐） |
| OPA | Center 3.10.0 | Center 接口 3.10.0、Relay 接口 1.1.0 | 两个模块均使用 v1 接口路径 |
| IntelliRouter | 0.1.0 | OpenAI 线格式为内部标准 | 经 Provider 适配器转换其他厂商协议 |
| openjiuwen-e2a | 0.3.0 | E2A `1.0` | 仅数据结构；行为与接口由消费仓库各自持有并同步 |

## 3. 传输与接口一览

| 组件 | 对外接口 |
| --- | --- |
| MCP C++ SDK | Streamable HTTP（默认端点 `http://127.0.0.1:8000/mcp`）、stdio；工具 / 资源 / 提示词 / Sampling / Roots / 进度通知 |
| A2A C++ SDK | HTTP + JSON-RPC（示例默认端点 `http://127.0.0.1:8888/jsonrpc`）、Agent Card（`/.well-known/agent-card.json`）、SSE 流式、显式启用的任务列表、推送通知配置、自定义 `TaskStore` 扩展 |
| A2X Registry | REST API（`/api/...`，Swagger 见 `/docs`）、WebSocket 流式搜索、SSE 构建日志、Python 客户端、Web UI |
| OPA | 组织中心通过 HTTPS 提供 JSON-RPC，消息转发站提供 WSS 订阅和 HTTPS POST 投递 |
| A4P Python SDK | 8 个 POST 端点（`/a4p/v1/...`）+ 进程内门面（`A4PServer`） |
| A4P Java / ArkTS SDK | 进程内静态 API（`A4p.*`）；上下文 JSON 仅用于本地持久化，不作网络报文 |
| IntelliRouter | 异步 `completion` / `stream_completion` / `invoke` / `stream`；事件总线、Prometheus、Web 看板 |
| openjiuwen-e2a | Python 导入（`from e2a import ...`）；ACP / A2A ⇄ E2A 转换函数 |

## 4. 组件文档入口

各组件的完整文档（API、协议、部署细节）位于组件目录内，以下为经核对的实际清单。

### MCP C++ SDK（`MCP/cpp-sdk`，文档为中文）

[README](../../../MCP/cpp-sdk/README.md)（概述、环境要求、快速入门）· [API 总览](../../../MCP/cpp-sdk/docs/api/README.md) · [客户端 API](../../../MCP/cpp-sdk/docs/api/client.md) · [服务端 API](../../../MCP/cpp-sdk/docs/api/server.md) · [协议映射](../../../MCP/cpp-sdk/docs/api/protocol-mapping.md) · [依赖说明](../../../MCP/cpp-sdk/docs/dependencies.md) · [测试说明](../../../MCP/cpp-sdk/docs/testing.md) · [日志说明](../../../MCP/cpp-sdk/docs/logging.md) · [错误处理](../../../MCP/cpp-sdk/docs/errors.md) · [server_example 示例](../../../MCP/cpp-sdk/example/server_example/README.md) · [client_example 示例](../../../MCP/cpp-sdk/example/client_example/README.md)

### A2A C++ SDK（`A2A/cpp-sdk`，文档为中文）

[README](../../../A2A/cpp-sdk/README.md)（概述、快速入门、构建与示例）· [API 总览](../../../A2A/cpp-sdk/docs/api/README.md) · [客户端 API](../../../A2A/cpp-sdk/docs/api/client.md) · [服务端 API](../../../A2A/cpp-sdk/docs/api/server.md) · [协议映射](../../../A2A/cpp-sdk/docs/api/protocol-mapping.md) · [依赖说明](../../../A2A/cpp-sdk/docs/dependencies.md) · [测试说明](../../../A2A/cpp-sdk/docs/testing.md) · [日志说明](../../../A2A/cpp-sdk/docs/logging.md) · [错误处理](../../../A2A/cpp-sdk/docs/errors.md)

### A2X Registry（`AgentRegistry`，文档为中文）

[README](../../../AgentRegistry/README.md)（功能总览与快速开始）· [Agent Team 部署](../../../AgentRegistry/README_forAgentTeam.md) · [分布式部署](../../../AgentRegistry/README_forDistributed.md) · [Python 客户端](../../../AgentRegistry/client/README.md) · [Agent Team 客户端](../../../AgentRegistry/client/README_agentteam.md) · [Web UI](../../../AgentRegistry/ui/README.md) · [架构总览](../../../AgentRegistry/docs/architecture_overview.md) · [后端 API](../../../AgentRegistry/docs/backend_api.md) · [环境变量](../../../AgentRegistry/docs/environment.md) · [A2X 搜索设计](../../../AgentRegistry/docs/a2x_design.md) · [目录构建设计](../../../AgentRegistry/docs/build_design.md) · [注册设计](../../../AgentRegistry/docs/register_design.md) · [搜索流程设计](../../../AgentRegistry/docs/search_design.md) · [前端设计](../../../AgentRegistry/docs/frontend_design.md) · [鉴权设计](../../../AgentRegistry/docs/auth_design.md) · [心跳设计](../../../AgentRegistry/docs/heartbeat_design.md) · [集群设计](../../../AgentRegistry/docs/cluster_design.md) · [curl 测试用例](../../../AgentRegistry/docs/testing/curl_test_cases.md) · [etcd 冒烟测试](../../../AgentRegistry/docs/testing/etcd_backend_smoke_test.md) · [A2X 版本记录](../../../AgentRegistry/a2x_registry/a2x/VERSION.md)

### [OPA](../../../OPA/README.md)（`OPA`，文档为中文）

- **OPA-center** · [使用指南](../../../OPA/OPA-center/README.md) · [接口设计与样例](../../../OPA/OPA-center/docs/README.md) · [部署与升级](../../../OPA/OPA-center/deploy/README.md)
- **OPA-relay** · [部署与联调](../../../OPA/OPA-relay/README.md) · [接口设计与样例](../../../OPA/OPA-relay/docs/README.md) · [测试客户端](../../../OPA/OPA-relay/client/README.md)
- **OPA-client** · [协作客户端](../../../OPA/OPA-client/README.md) · [插件接入](../../../OPA/OPA-client/gateway/GATEWAY_INTEGRATION.md) · [Worker 插件](../../../OPA/OPA-client/worker/README.md) · [工作文件夹示例](../../../OPA/examples/README.md)

### A4P Python SDK（`A4P-python-sdk`，文档为中文）

[README](../../../A4P-python-sdk/README.md) · [协议规范 A4P_PROTOCOL](../../../A4P-python-sdk/A4P_PROTOCOL.md) · [SDK 设计 A4P_SDK_DESIGN](../../../A4P-python-sdk/A4P_SDK_DESIGN.md) · [MCP 集成示例](../../../A4P-python-sdk/examples/note_mcp_a4p/README.md) · [测试说明](../../../A4P-python-sdk/tests/README.md)

### A4P Java SDK（`A4P-java-sdk`，中英双语）

[README（中文）](../../../A4P-java-sdk/README_zh.md) · [README (EN)](../../../A4P-java-sdk/README.md) · [API 参考（中文）](../../../A4P-java-sdk/docs/API_zh.md) · [API reference (EN)](../../../A4P-java-sdk/docs/API.md) · [规范化 JSON 与签名字节规则（中文）](../../../A4P-java-sdk/docs/serialization_and_signature_rules_zh.md) · [Serialization & signature rules (EN)](../../../A4P-java-sdk/docs/serialization_and_signature_rules.md) · [版本记录](../../../A4P-java-sdk/VERSION.md) · [示例说明](../../../A4P-java-sdk/examples/README.md) · [Docker 构建环境（中文）](../../../A4P-java-sdk/docker/README_zh.md) · [Docker (EN)](../../../A4P-java-sdk/docker/README.md)

### A4P ArkTS SDK（`A4P-arkts-sdk`，中英双语）

[README（中文）](../../../A4P-arkts-sdk/README_zh.md) · [README (EN)](../../../A4P-arkts-sdk/README.md) · [Docker 工具链（中文）](../../../A4P-arkts-sdk/docker/README_zh.md) · [Docker (EN)](../../../A4P-arkts-sdk/docker/README.md)

### IntelliRouter（`intelli_router`，文档为中文）

[README](../../../intelli_router/README.md)（特性、策略介绍、示例与快速上手）· [API 参考](../../../intelli_router/API.md)（含策略契约、流式语义、错误分类）

### openjiuwen-e2a（`openjiuwen-e2a`）

[README](../../../e2a-python-sdk/README.md)（包定位、结构、消费方式；完整 E2A 协议规范位于 agent-gateway 仓库的 `docs/zh|en/reference/e2a-protocol.md`）

---

## 返回导航

- [返回文档首页](../../README.md)
- [如何选择组件](../how-to/choose-a-component.md)
- [构建与测试指南](../how-to/build-and-test.md)
