---
name: jw-docs
description: 审视代码变更对用户文档的影响并同步维护 agent-protocol 的根 README（中英）、各项目 README 与项目内 docs（API、协议、测试等）、根 docs/ 及 examples/，中文为权威源、英文对称，保持组件矩阵与索引可达、示例可运行。适用于开发收尾的文档审视与用户直接提出的用户文档更新；不维护 .agents/agent-docs 开发记忆。
---

# jw-docs

开发收尾从 jw-dev 接入（变更范围、用户可见影响、示例与配置的实际变化），或处理用户直接提出的用户文档需求。
本 skill 只维护用户可见文档：根 README、各项目 README 与项目内 docs、根 docs/、examples/；
spec / feature / bugfix 等开发记忆仍由 jw-dev 维护，不在此扩写。
文档修改范围以触发对照命中的受影响文档为准：命中 wire 契约、跨组件关系或新增项目时，
受影响的跨语言 SDK 文档与根级文档（根 README、docs 索引、component-matrix 等）同属本次
同步义务，不得以范围纪律为由跳过；本次变更未命中的项目文档不顺手修改。

## 触发对照

代码收尾时按实际改动逐行核对，命中即定位具体文档执行同步；
全部未命中时在交付说明记录「已审视、无需更新」的结论：

| 代码变化 | 审视与同步点 |
| --- | --- |
| 新增用户可见能力、公开 API | 所在项目 README「主要特性」、项目内快速开始、根 README「核心能力/组件选型」 |
| 公开签名、参数、默认值、wire 字段或错误码变化 | 所在项目 API 文档、协议文档（如 [A4P_PROTOCOL.md](../../../A4P-python-sdk/A4P_PROTOCOL.md)、序列化/签名规则）、[component-matrix](../../../docs/zh/reference/component-matrix.md) 兼容说明、受影响的跨语言 SDK 文档 |
| 配置项、环境变量、启动方式变化 | 所在项目 README 与对应参考页（如 AgentRegistry `docs/environment.md`） |
| 构建、依赖或平台要求变化 | 所在项目 README（含 `docs/dependencies.md`）、[build-and-test](../../../docs/zh/how-to/build-and-test.md) 对应小节 |
| 安装模式、部署形态或运维方式变化 | 部署与受众变体 README（`README_forAgentTeam.md`、`README_forDistributed.md`、`docker/README*.md`）、backend_api 的安装模式可用性、architecture_overview 的安装模式与依赖 |
| 测试组织、入口或运行方式变化 | 所在项目测试文档（如 cpp-sdk `docs/testing.md`、AgentRegistry `docs/testing/`）、快速开始「运行测试」小节 |
| 跨组件关系、选型或仓库结构变化 | 根 README、docs/zh/how-to/choose-a-component.md、docs/zh/explanation/architecture.md |
| 示例或可运行链路变化 | 所在项目 examples/、快速开始中的命令与预期输出 |
| 纯内部实现、无用户可见影响 | 不改文档；在交付说明记录核对结论 |

## 文档地图

- 根 `README.md` / `README_zh.md`：生态入口（核心能力、组件选型、仓库结构、快速开始入口表、文档导航），中英成对。
- 各项目 `<project>/README.md`（双语项目另有 `README_zh.md`）：项目主文档，语言沿用项目现状，
  并在 component-matrix 中标注；`MCP|A2A/cpp-sdk/README.md` 与 `AgentRegistry/client/`、`ui/` 等子包 README 同理。
- 项目内 docs（各项目目录内）：
  - 快速开始：`docs/quick-start_zh.md` 与 `quick-start.md`；
  - API 文档：cpp-sdk `docs/api/`、`intelli_router/API.md`、`AgentRegistry/docs/backend_api.md`、
    `A4P-java-sdk/docs/API*.md`；
  - 协议与规则文档：`A4P-python-sdk/A4P_PROTOCOL.md`、`A4P_SDK_DESIGN.md`、
    `A4P-java-sdk/docs/serialization_and_signature_rules*.md`；协议事实以协议文档为权威，
    wire 字段、签名规则或错误码变化时核对覆盖：协议模型与角色、流程时序、wire 字段规范、
    签名与验签（canonical JSON 单列）、HTTP 端点、版本与跨语言兼容；
    先改协议文档，再同步各语言实现的 API 文档与 README；
  - 解释与设计文档：`AgentRegistry/docs/*_design.md`、`architecture_overview.md`；
  - 参考与环境：`environment.md`、`errors.md`、`logging.md`、`dependencies.md`、`VERSION.md`；
  - 测试文档：cpp-sdk `docs/testing.md`、AgentRegistry `docs/testing/`。
- 部署与受众变体：`AgentRegistry/README_forAgentTeam.md`、`README_forDistributed.md`、
  `client/README_agentteam.md`、`A4P-java-sdk` / `A4P-arkts-sdk` 的 `docker/README*.md`。
- 根 `docs/README.md` / `docs/README_EN.md`：跨组件文档索引；`docs/zh/`、`docs/en/` 收录跨组件
  how-to / reference / explanation，中文为权威源、英文结构对称。
- `docs/zh/reference/component-matrix.md` 第 4 节：各组件文档入口清单，新增项目或文档必须登记。
- 新增项目时同步：根 README 组件表与仓库结构、docs 索引、component-matrix、build-and-test。

## 同步流程

1. 先读目标文档现状再最小化修改，保持原文结构与措辞习惯，不按模板重写全文。
2. 双语文档先改中文版再同步英文版，结构对称，不逐句直译；单语文档沿用其语言，不虚构另一语言版本。
3. 示例必须引用真实存在的代码路径与可运行命令；代码变化后核对示例是否仍成立，不虚构输出。
4. 新增 / 移动 / 删除文档时更新 docs 索引（README.md / README_EN.md）、component-matrix 第 4 节
   及引用它的链接（根 README、docs 内互链）。
5. 文档改动并入 jw-dev 的提交计划，遵循 [git-workflow.md](../../rules/git-workflow.md) 的提交与文档同步规范；
   不单独提交或创建 PR。

## 模板

- README（根 / 组件与子包 / 部署与受众变体 / 示例）骨架见 [readme-template.md](references/readme-template.md)。
- 新建 docs/ 页面不另设骨架：按文档地图找同族最近的同类文档作结构参照，保持其章节与措辞习惯；
  API 文档区分三种形态——HTTP 端点参照 `AgentRegistry/docs/backend_api.md`、
  语言 API 参照 `intelli_router/API.md`、协议映射参照 cpp-sdk `docs/api/protocol-mapping.md`，不混用。

## 交接

从 jw-dev 接收：变更范围、用户可见影响、示例与配置的实际变化。
交回检视 / 交付：更新的文档位置、双语同步结论、已审视无需更新的项。
纯文档任务（不改代码）直接按本 skill 执行，触发对照反向核对文档与代码是否一致；
不虚构命令与结果，未核实的内容标注待确认。
