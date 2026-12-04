# agent-protocol 技术定位与项目检视参考

依据本仓 `59f2cff8488bd0b61f1960bcd413b09cd644f6a4` 的实际代码整理（2026-12-02）。
这是检视导航，不是全仓代码审计，也不替代项目维护的权威规约。待审版本发生变化时重新读取实际文件；不要硬编码本文未列出的能力值、默认值或状态数量。

## 仓库定位

openJiuwen 生态的 Agent 互操作协议 SDK 与服务注册中心 monorepo。每个顶层目录是独立项目，
独立构建、独立发布，无仓内互引。
下游 agent-gateway / jiuwenswarm 以 git+rev 引用本项目产物（如 openjiuwen-e2a）；
改公共契约需说明实际核对的下游版本。

## 项目与依据导航

表中路径均为当前真实存在的入口。先读变更所在项目的 AGENTS.md，再向下读取实际影响的子目录。
集中 spec（`.agents/agent-docs/specs/<project>/`）正在建立；找不到相应规约时记录缺口，使用真实导出、项目 docs 和行为测试，不虚构模块规范。

| 项目 | 技术职责与需审视的边界 | 入口与文档 |
|---|---|---|
| `A4P-python-sdk` | A4P 授权协议 Python SDK（包 `a4p`）：mandate/token、Ed25519/WebAuthn 签名；Python>=3.10，hatchling。 | [src/a4p](../../../../A4P-python-sdk/src/a4p)（operation/intent/user_signature）；[A4P_PROTOCOL.md](../../../../A4P-python-sdk/A4P_PROTOCOL.md)、[A4P_SDK_DESIGN.md](../../../../A4P-python-sdk/A4P_SDK_DESIGN.md)；tests/{unit,integration,examples} |
| `A4P-java-sdk` | Maven `io.openjiuwen:a4p-java-sdk`，Java 17，支付意图协议 wire 1.0；javadoc doclint 强制。 | [src/main/java/io/openjiuwen/a4p](../../../../A4P-java-sdk/src/main/java/io/openjiuwen/a4p)；[docs/API.md](../../../../A4P-java-sdk/docs/API.md)、[序列化与签名规则](../../../../A4P-java-sdk/docs/serialization_and_signature_rules.md)；scripts/{build,ut}.sh |
| `A4P-arkts-sdk` | HarmonyOS HAR 库（模块 `a4p`），hvigor 构建，SDK 5.0.0(12)；由 Java SDK 移植，共享 canonical JSON 与错误码。 | [a4p/src/main/ets](../../../../A4P-arkts-sdk/a4p/src/main/ets)（api/internal/models）；[code-linter.json5](../../../../A4P-arkts-sdk/code-linter.json5)；scripts/build.sh |
| `AgentRegistry` | 包 `a2x-registry`：FastAPI 注册中心 + A2X 层次目录 LLM 搜索；`client/` 是独立子包 `a2x-registry-client`（仅 httpx）；`ui/` 前端与 launcher。 | [a2x_registry](../../../../AgentRegistry/a2x_registry)（backend/a2x/vector/traditional/auth/register/cluster/heartbeat/instance/image/common）；[curl 测试用例](../../../../AgentRegistry/docs/testing/curl_test_cases.md)、[backend_api.md](../../../../AgentRegistry/docs/backend_api.md) |
| `intelli_router` | 包 `intelli-router`：轻量 LLM 代理路由 SDK，核心依赖仅 httpx；extras test/metrics/bedrock 可选。 | [intelli_router](../../../../intelli_router/intelli_router)（core/router/strategy/provider/health/cache/observability/parser/utils）；[API.md](../../../../intelli_router/API.md) |
| `openjiuwen-e2a` | 发行名 `openjiuwen-e2a`、导入名 `e2a`：jiuwenswarm 与 gateway 间共享的 E2A 信封协议数据包；**零运行时依赖（纯标准库）**，Python>=3.11,<3.14。 | [e2a](../../../../openjiuwen-e2a/e2a)（models/wire_codec/adapters/auth/constants + acp/ + sdk/）；README.md |
| `A2A/cpp-sdk` | A2A 协议 v1.0 C++ SDK（`a2a_cpp`，liba2a.so）：客户端/服务端，HTTP+JSON-RPC；CMake>=3.15、C++17；`.clang-format` 已配置。 | [include](../../../../A2A/cpp-sdk/include)、[src](../../../../A2A/cpp-sdk/src)（client/server/transport/event 等）；[protocol-mapping](../../../../A2A/cpp-sdk/docs/api/protocol-mapping.md)；scripts/{build,run_ut}.sh |
| `MCP/cpp-sdk` | MCP C++ SDK（`mcp`，libmcp.so）：Streamable HTTP/stdio，鉴权/Sampling/进度/Roots；`-Wall -Werror`；ST 测试由 `MCP_ENABLE_ST_TESTS` 开关。 | [include/mcp](../../../../MCP/cpp-sdk/include/mcp)、[src](../../../../MCP/cpp-sdk/src)（client/server/transport/net/auth 等）；[docs/testing.md](../../../../MCP/cpp-sdk/docs/testing.md)；scripts/{build,run_ut}.sh |

仓级脚本：`scripts/build-sdk.sh` 分发到各项目 scripts/build.sh；`scripts/run-ut.sh` 覆盖 A4P-java-sdk 与 MCP/cpp-sdk。

## 重点审视边界

- 跨语言一致性：A4P 三语言 SDK 共享 wire 1.0、canonical JSON 与错误码；改序列化/签名规则需核对
  三语言实现与测试向量，不以某一语言的通过推断其余语言一致。
- 协议数据包：openjiuwen-e2a 保持零运行时依赖；新增字段/枚举核对 wire_codec 兼容、
  旧数据读者与下游 git+rev 消费者，不引入第三方运行时依赖。
- 注册中心：AgentRegistry 的 curl 用例与落库验证见 `docs/testing/curl_test_cases.md`；
  核对鉴权、心跳、实例状态与集群边界。
- 路由 SDK：intelli_router 核心依赖仅 httpx；optional extras 不得因顶层 import 变成强制依赖。
- C++ SDK：A2A/MCP 依赖系统包优先 + FetchContent；MCP 全局 `-Werror`，新增代码零警告；
  A2A 遵守 `.clang-format`。协议改动核对各自 docs/api 与协议映射文档。
- 公共面：各项目 `__init__.py`/导出、API.md、README 示例都可能是公共使用面；
  检查签名、默认值、异常/错误码与序列化形态，不只查仓内直接 import。

## 验证和文档口径

- 各项目测试入口见项目 AGENTS.md；单测不依赖真实网络/密钥，需要真实服务的验证如实说明前提。
- 本地不运行仓库未配置的格式化与静态检查；ArkTS 的 code-linter 是已配置规则，按其执行。
- 公共变化同步各项目 API/用户文档与示例；跨仓兼容需说明实际核对的下游 rev，
  只读仓内测试不能声称下游已完成端到端验证。