# 如何选择组件

本文帮助你在 agent-protocol 的组件中做出选择：先按接入需求定位组件，再按运行环境（语言 / 平台 / 部署形态）确认实现，最后了解哪些组件适合组合使用。

> 各组件可独立使用，无需同时引入其他组件；分别构建和安装。

## 1. 按接入需求定位

| 接入需求 | 组件 | 在应用中的作用 |
| --- | --- | --- |
| 访问工具、资源和提示词 | MCP C++ SDK | 通过 MCP 客户端 / 服务端连接智能体和外部能力 |
| 委派任务给其他智能体 | A2A C++ SDK | 交换消息、跟踪任务状态并接收流式结果 |
| 寻找合适的服务或协作对象 | A2X Registry | 注册服务元数据、发现能力并协调服务可用状态 |
| 按职责找到组织内的在线助手并发消息 | [OPA](../../../OPA/README.md) | 通过组织中心查询名片和连接号，由消息转发站投递 |
| 在用户批准的范围内执行操作 | A4P Python SDK | 获取可验证授权，并在受保护操作执行前校验授权范围 |
| 在批准的意图范围内授权并执行支付 | A4P Java SDK | 验证签名链，在执行全生命周期内落实支付约束 |
| 在 HarmonyOS 上运行支付意图全流程 | A4P ArkTS SDK | 在鸿蒙应用内构建签名意图链并落实支付约束 |
| 在多个 LLM 部署间智能路由请求 | IntelliRouter | 池化模型端点，按请求选择最优部署，失败自动切换 |

## 2. 易混点：两个「A4P」

仓库中有两个同名的 A4P，**是不同的协议**，仅共享名字：

| | A4P Python SDK | A4P Java / ArkTS SDK |
| --- | --- | --- |
| 全称 | Agentic Authentication, Authorization, and Audit Protocol | A4P 支付意图协议（Agent-to-Agent Payment） |
| 解决的问题 | 敏感操作前的可验证用户授权 | 支付意图的签发、授权与执行记账 |
| 授权对象 | Operation Mandate（单次操作）/ Intent Mandate / Token（范围与次数） | 带签名的支付意图（L1/L2/L3 签名链 + 授权快照） |
| 签名方式 | Ed25519（A4P Server）、Ed25519 或 WebAuthn/passkey（用户） | `RSA3072`，经 `Signer` / `SignatureVerifier` 注入，SDK 不内置 |
| 适用场景 | 保护工具服务（如 MCP 工具）的调用边界 | 支付 / 交易类业务，跨服务端与端侧（HarmonyOS） |

选择依据：要给「智能体执行操作」加授权闸门 → Python SDK；要做「支付意图」的生命周期与额度控制 → Java / ArkTS SDK（Java 面向服务端，ArkTS 面向鸿蒙端侧，两者报文互通）。

## 3. 按运行环境确认

| 环境 | 推荐 |
| --- | --- |
| C++ 技术栈、嵌入式 / 高性能场景（Linux / macOS） | MCP C++ SDK、A2A C++ SDK |
| Python 服务端（≥ 3.10） | A2X Registry、A4P Python SDK |
| Linux x86_64 服务器、Rust ≥ 1.91、Nginx 与 Nchan | OPA |
| Python ≥ 3.11，JiuwenSwarm 和 Gateway 插件 | [OPA Client](../../../OPA/OPA-client/README.md) |
| Python ≥ 3.9、LLM 网关 / 代理场景 | IntelliRouter |
| JVM 服务端（JDK ≥ 17，Maven ≥ 3.9） | A4P Java SDK |
| HarmonyOS 应用（DevEco Studio 5.0+，API 12） | A4P ArkTS SDK |

## 4. 组件组合的常见形态

组件之间没有代码级强制依赖，以下组合是仓库内实际支持 / 演示过的用法：

| 组合 | 形态 |
| --- | --- |
| A2X + A2A | A2X 直接注册 A2A 智能体（按 `agent_card_url` 抓取 Agent Card 或内联卡片）；Agent Team 场景：在 A2X 预订空白智能体 → 队长与队员经 A2A 点对点协商（不经注册中心）→ 回写带团队角色的卡片，解散时归还空白位 |
| A4P Python + MCP | 用 A4P 保护 MCP 工具服务：`examples/note_mcp_a4p` 演示笔记管理 MCP Server 中仅高风险工具 `delete_note` 要求 Operation Mandate 或 Intent Token |
| A4P Java + A4P ArkTS | 同一支付意图协议的两侧实现：共享规范化 JSON 规则、错误码表与报文字段名，`RSA3072` 套件跨语言互操作；Java SDK 即由 ArkTS SDK 移植而来 |
| agent-gateway + openjiuwen-e2a | agent-gateway（另一仓库）通过 git 子目录依赖钉住本仓库的 `openjiuwen-e2a`，作为其 Gateway ⇄ AgentServer 的 E2A 统一信封协议包；E2A 预留了 `a4p.authorization.*` / `a4p.config.*` 桥接方法命名空间 |

注意：A2X 的 LLM 调用（能力目录构建与语义导航）使用其内置的轻量多 Provider 客户端，与 IntelliRouter 相互独立。

## 5. 边界：什么时候不是本仓库

- 需要 **Agent 运行时 / 编排**（Agent 循环、工具沙箱、工作区）→ openJiuwen 生态的 jiuwenswarm 与 agent-gateway，不在本仓库。
- 需要 **渠道接入**（IM、Web、TUI）→ agent-gateway。
- A4P Java / ArkTS SDK **不含**支付渠道对接：真实支付由应用完成，SDK 负责意图与账本约束。

## 参考导航

- 组件 × 语言 × 平台 × 依赖明细：[组件清单参考](../reference/component-matrix.md)
- 各组件最短上手路径：各组件 `docs/` 目录下的快速开始（索引见文档首页），如 [快速开始（MCP C++ SDK）](../../../MCP/cpp-sdk/docs/quick-start_zh.md)
- 生态级组件关系图：[生态架构说明](../explanation/architecture.md)

---

## 返回导航

- [返回文档首页](../../README.md)
- [快速开始（MCP C++ SDK）](../../../MCP/cpp-sdk/docs/quick-start_zh.md)
- [生态架构说明](../explanation/architecture.md)
