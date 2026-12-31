# 生态架构说明

本文解释 agent-protocol 仓库的定位、组件划分、组件间关系与关键设计决策。

## 定位

agent-protocol 是 [openJiuwen](https://github.com/openJiuwen-ai) 生态中面向**智能体互操作**的协议 SDK 与服务注册中心集合（monorepo）。

一个智能体应用除了模型与任务逻辑，还需要：接入外部能力、找到协作对象、交换消息与任务结果、约束「代理用户执行」的权限边界、在多个模型部署间选路。本仓库用一组互补组件覆盖这些横切需求；**各组件可独立使用，独立构建安装，相互之间没有代码级依赖**。

```text
agent-protocol/
├── 协议 SDK ──────────────────────────────────────────────────
│   MCP/cpp-sdk         智能体 ⇄ 工具 / 资源 / 提示词（MCP）
│   A2A/cpp-sdk         智能体 ⇄ 智能体（A2A，HTTP + JSON-RPC）
│   A4P-python-sdk      可验证用户授权（Operation / Intent Mandate）
│   A4P-java-sdk        支付意图协议（服务端，JVM）
│   A4P-arkts-sdk       支付意图协议（端侧，HarmonyOS）
│   e2a-python-sdk      E2A 统一信封（内部共享数据包）
├── 服务设施 ──────────────────────────────────────────────────
│   AgentRegistry/      A2X Registry：服务注册、发现与协同
│   OPA/                组织个人智能体的协作客户端、目录查询与消息转发
│   intelli_router/     IntelliRouter：LLM 部署池化与智能路由
└── scripts/            仓库级 CI 构建入口（build-sdk.sh / run-ut.sh）
```

## 各组件解决什么问题

| 组件 | 问题 | 核心抽象 |
| --- | --- | --- |
| MCP C++ SDK | 智能体如何使用外部工具 / 资源 / 提示词 | `McpClient` / `McpServer` + Streamable HTTP / stdio 传输 |
| A2A C++ SDK | 智能体之间如何委派任务、跟踪进度 | Agent Card 发现 + `Task` / `Message` + 流式事件 |
| A2X Registry | 如何找到合适的服务或协作对象，如何协调可用状态 | 服务卡片 + 状态机（online / busy / offline）+ 预订租约 + 能力目录 |
| [OPA](../../../OPA/README.md) | Gateway 如何找到组织内的在线助手并向其发消息 | OPA Client 通过宿主插件将委托交给 OPA Service，OPA-center 管理名片、公钥和在线绑定，OPA-relay 按连接号转发 |
| A4P Python SDK | 敏感操作前如何落实可验证的用户授权 | 四角色分离 + Ed25519 / WebAuthn 签名的 Mandate / Token |
| A4P Java / ArkTS SDK | 支付意图如何在多参与方之间签发、授权与记账 | L1/L2/L3 签名链 + 冻结授权快照 + 只追加账本 |
| IntelliRouter | 多个 LLM 部署端点如何池化、选路与故障转移 | `Deployment` 池 + 8 种可插拔路由策略 + 健康状态机 |
| openjiuwen-e2a | Gateway 与 AgentServer 之间用什么统一载荷 | `E2AEnvelope` / `E2AResponse` + ACP / A2A 适配器 |

## 组件关系

组件之间没有调用依赖，但存在协议层的协同点：

```text
   A2X Registry ── 注册 / 发现（Agent Card）──▶ A2A 智能体 ──A2A──▶ 对端智能体
        │ 预订空白位（Agent Team）                   │
        └───────────────────────────────────── P2P 协商（不经注册中心）

   A4P Python SDK ──授权闸门──▶ MCP 工具服务
   （note_mcp_a4p 示例：仅高风险工具要求 Mandate / Token）

   A4P Java SDK ⇄ A4P ArkTS SDK
   （同一支付意图协议：共享规范化 JSON 规则 / 错误码 / 字段名，RSA3072 互操作）

   agent-gateway（另一仓库）──git 子目录钉住──▶ openjiuwen-e2a
   （E2A 是 Gateway ⇄ AgentServer 的统一信封；预留 a4p.authorization.* 桥接命名空间）
```

- **A2X + A2A**：A2X 的注册对象本身就是 A2A 智能体（按 `agent_card_url` 抓取或内联卡片）；Agent Team 模式下，队长在 A2X 预订空白智能体、成员间直接走 A2A 协商，注册中心只负责可见性与独占协调。
- **A4P + MCP**：A4P 的被保护方（Tool Server）典型形态就是 MCP 工具服务；仓库内 `note_mcp_a4p` 示例演示了「低风险工具直通、高风险工具持证执行」的分层。
- **A4P Java + ArkTS**：同一协议的两侧实现。Java SDK 由 ArkTS SDK 移植而来，两侧必须产出逐字节一致的签名字节，因此规范化 JSON 规则只保留一份真源（`A4P-java-sdk/docs/serialization_and_signature_rules.md`）。
- **agent-gateway + openjiuwen-e2a**：E2A 包只含纯数据结构（dataclass / enum / 常量，零运行时依赖），行为与接口由消费仓库各自持有副本同步维护，禁止反向 import；消费方以 git 子目录 + commit 钉住。
- **IntelliRouter**：独立使用。A2X 自身的 LLM 调用（目录构建与语义导航）用的是其内置轻量多 Provider 客户端，不是 IntelliRouter。

## 关键设计决策

- **组件独立可用**：任何组件都可以单独引入，不要求同时采用其他组件；仓库级 CI 入口（`scripts/build-sdk.sh`）也按项目分派，互不联动。
- **同名协议的分层**：仓库内存在两个「A4P」——授权协议（Python）与支付意图协议（Java / ArkTS），二者是不同协议，选型时按需求区分（详见[如何选择组件](../how-to/choose-a-component.md)）。
- **跨语言签名一致性**：支付意图协议以 JCS（RFC 8785）规范化 JSON 为签名输入，UTF-8 编码后签 Base64URL（无填充）；验证方只凭 `keyIdentifier` 从可信注册表解析密钥、拒绝与密钥不兼容的 `alg`，不信任报文自带的 `alg`（防算法 / 密钥混淆）。
- **签名/验签实现不内置**：A4P Java / ArkTS SDK 不捆绑任何签名实现，经 `Signer` / `SignatureVerifier` 注入；测试夹具中的签名器是确定性测试替身，明确标注不得用于真实授权。
- **账本在内存，持久化归应用**：A4P Java / ArkTS 的执行上下文与账本不落盘；持久化、数据库加锁、防重放与密钥-身份绑定是接入方的责任。上下文 JSON 仅用于本地持久化，不作网络报文。
- **A2X 的 LLM 依赖分层**：注册 / 查询 / 注销等基础操作不需要任何模型配置；只有 A2X 语义搜索、Traditional 搜索与能力目录构建需要 `llm_apikey.json`，可对接任意 OpenAI 兼容接口并多 Provider 轮询。
- **协议版本与 SDK 版本解耦**：支付意图协议以报文 `version` 字段治理兼容性（当前 `1.0`），与 HAR / Maven 构件版本无关；E2A 同样以 `protocol_version` 字段独立于包版本。
- **C++ 依赖系统优先**：两个 C++ SDK 的三方库按「系统包优先、缺失时 FetchContent 兜底」解析，便于发行版打包与离线裁剪。
- **纯数据结构包**：openjiuwen-e2a 只放数据结构与常量，不放行为接口，避免消费仓库反向依赖，测试中内置守卫用例断言不引入 jiuwenswarm / gateway 模块。

## 非目标

- 不提供 Agent 运行时或编排（Agent 循环、工具沙箱、工作区管理属于 jiuwenswarm / agent-gateway）。
- 不做渠道接入（IM、Web、TUI 均由 agent-gateway 承担）。
- A4P Java / ArkTS SDK 不对接支付渠道：真实支付由应用完成，SDK 负责意图、签名链与账本约束。
- 不内置密钥管理：密钥的生成、保管与轮换全部由接入方负责。

---

## 返回导航

- [返回文档首页](../../README.md)
- [如何选择组件](../how-to/choose-a-component.md)
- [组件清单参考](../reference/component-matrix.md)
