---
description: Shared instructions for AI coding assistants in agent-protocol.
---

# AGENTS.md

Shared instructions for AI coding assistants working in `agent-protocol`.
Keep this file specific, factual, and cross-tool. Prefer nearby code and
tests over assumptions.

本仓是 monorepo：**每个顶层目录是一个独立项目**，独立构建、独立发布，无仓内互引。
项目级事实以各项目 `AGENTS.md` 与其 `pyproject.toml` / `pom.xml` / `oh-package.json5` 为准。

## What This Repo Is

openJiuwen 生态的 Agent 互操作协议 SDK 与服务注册中心：

- `A2A/`：Agent2Agent 协议 v1.0 C++ SDK（客户端/服务端，HTTP+JSON-RPC）。
- `MCP/`：Model Context Protocol C++ SDK（Streamable HTTP/stdio，含鉴权）。
- `A4P-python-sdk/`：A4P 授权协议 Python SDK（包 `a4p`）。
- `A4P-java-sdk/`：A4P 授权协议 Java SDK（Maven，Java 17）。
- `A4P-arkts-sdk/`：A4P 授权协议 HarmonyOS ArkTS SDK（HAR）。
- `AgentRegistry/`：A2X 注册中心服务（包 `a2x-registry`）与独立客户端子包 `client/`。
- [OPA/](OPA/README.md)：组织个人智能体的协作客户端（Python）、组织中心（Rust）和消息转发站（Nginx + Nchan）。
- `intelli_router/`：轻量 LLM 代理路由 SDK（包 `intelli-router`）。
- `e2a-python-sdk/`：E2A 信封协议共享数据包（发行名 `openjiuwen-e2a`，导入名 `e2a`，零运行时依赖）。
- `scripts/`：仓级构建/测试分发脚本（build-sdk.sh、run-ut.sh）。

## Instruction Priority

- Follow system, tool, and user instructions first, then this file, then
  project-level `AGENTS.md`, then module-local docs.
- Before changing behavior, inspect the touched project, its exported
  surface, and nearby tests/examples.
- Prefer small, targeted diffs. 一次改动只针对一个项目，不跨项目顺手重构。

## Core Boundaries

- 各项目独立构建、无仓内互引；不新增跨项目 import 或共享运行时状态。
- 下游 agent-gateway / jiuwenswarm 以 git+rev 引用本项目产物；改公共契约需核对下游消费与兼容。
- A4P 三语言 SDK 共享 wire 1.0、canonical JSON 与错误码；改序列化/签名规则需三语言核对。
- openjiuwen-e2a 保持零运行时依赖（纯标准库）。

## Commands

各项目入口见其 `AGENTS.md`。仓级：

- Build SDKs: `bash scripts/build-sdk.sh`（分发到各项目 scripts/build.sh）
- Unit tests (java/MCP): `bash scripts/run-ut.sh`
- 文档索引：`python .agents/skills/jw-design/scripts/sync_documents.py`
  （复用任一含 PyYAML 的 Python 项目 `.venv`，如 `AgentRegistry/.venv`）

## More Detail

- Code style（多语言总则）: `.agents/rules/code-style.md`
- Testing（各项目入口与证据口径）: `.agents/rules/testing.md`
- Git workflow: `.agents/rules/git-workflow.md`
- 项目级规范：`A2A/AGENTS.md`、`MCP/AGENTS.md`、`A4P-python-sdk/AGENTS.md`、
  `A4P-java-sdk/AGENTS.md`、`A4P-arkts-sdk/AGENTS.md`、`AgentRegistry/AGENTS.md`、
  [OPA/AGENTS.md](OPA/AGENTS.md)、`intelli_router/AGENTS.md`、`e2a-python-sdk/AGENTS.md`
- 检视导航：`.agents/skills/jw-review/references/technical-route.md`

## AI coding 流程与文档基础设施

本仓库项目级 skill 维护在 `.agents/skills/`，按当前任务阶段读取：

- `.agents/skills/jw-coding-flow/SKILL.md`：需求、设计、开发、检视与交付的流程入口。
- `.agents/skills/jw-design/SKILL.md`：仅设计阶段，包含设计概览、架构和特性方案参考。
- `.agents/skills/jw-dev/SKILL.md`：开发、测试、契约同步及 feature / bugfix 记忆维护。
- `.agents/skills/jw-review/SKILL.md`：代码检视入口；按 agent-protocol 技术定位、项目 AGENTS/spec 审视工作区、提交或分支差异，核对跨层影响、兼容与回归证据并交接复查，不限定 PR 场景。
- `.agents/skills/jw-testing/SKILL.md`：独立撰写与维护转测文档，输出暂存本地被忽略的 designs/testing/，不进入设计生命周期或索引。
- `.agents/skills/jw-docs/SKILL.md`：用户文档维护；代码变更收尾时审视根 README（中英）、各项目 README、根 docs/、项目内 docs 与 examples/ 是否需要同步，中文为权威源、英文对称。

**编码开发必须使用 jw-coding-flow**：凡是实现特性、修复缺陷、重构或补写测试等改动代码的任务，动手前先读取
`.agents/skills/jw-coding-flow/SKILL.md`，按其阶段路由与强制要求选择 jw-design / jw-dev 等阶段 skill，不得跳过直接改代码。

集中 spec 正在按项目逐步建立；缺失时以真实代码、各项目 docs 与行为测试为依据，不虚构模块规范。

实际资产位于 `.agents/agent-docs/` 的 `designs/`、`specs/`、`features/`、`bugfix/`。
新 design 使用 `D-YYYYMMDD-HHMM-<slug>`；feature / bugfix 使用 `F_` / `B_` 加 `YYYYMMDD_HHMM` 和主题。时间均采用 Asia/Singapore，
精确到分钟；spec 使用 `specs/<project>/S_NN_<slug>.md`。具体位置与交接规则见对应 skill。
不运行格式化工具或仓库未配置的静态检查。

## D / F / B / S 文档约定

文档根目录为 `.agents/agent-docs/`；元数据、作者与索引规则见 `.agents/skills/jw-design/references/document-metadata.md`。

| 类型 | 用途 | 位置 |
|---|---|---|
| D | 开发前方案、取舍与真实评审/确认 | `designs/proposals/` → `active/` → `archive/` |
| F | 实际实施、开发决策、设计偏差、验证与遗留 | 新文件直接放 `features/F_YYYYMMDD_HHMM_<slug>.md`，不分项目子目录 |
| B | 故障现象、根因、修复决策与回归证据 | `bugfix/<project>/B_YYYYMMDD_HHMM_<slug>.md` |
| S | 当前有效契约、接口、状态与不变量 | `specs/<project>/S_NN_<slug>.md` |

受管文档（含说明与生成索引）必须有 YAML frontmatter。author 使用创建时仓库有效的 Git user.name，author_email 使用对应 user.email；后续普通修改不覆盖原作者；作者未确认前保持 null，不猜测署名。
F/B 必须显式声明 designs；有 D 填完整标识列表，无独立 D 填 [] 并写 design_note，历史待核实用 null 并说明。
`modules` 以项目目录为一级路径（如 `AgentRegistry/a2x_registry`），不省略项目前缀；files 记录实际代码范围。
写作、修改、迁移文档后在本任务中自动执行：

```bash
python .agents/skills/jw-design/scripts/sync_documents.py --document <本次新建文档路径>
```

执行 Python 前初始化含 PyYAML 的项目环境；仅刷新索引时省略 --document。工具维护根总索引及 D/F/B/S 分类索引，不手工改索引。
这项同步是写作收尾，不安装 watcher/Git hook，不授权提交；检视阶段保持候选只读。转测资料继续由 jw-testing 独立管理，不进入正式索引。