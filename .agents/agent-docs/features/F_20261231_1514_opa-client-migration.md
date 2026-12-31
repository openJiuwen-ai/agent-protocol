---
title: OPA Client 及个人工作文件夹示例迁移
type: F
author: ZhangRan-Zora
author_email: hidadamao@gmail.com
created: 2026-12-31
updated: 2026-12-31
modules: [OPA/OPA-client, OPA/examples]
designs: []
design_note: 按已确认的迁移范围复用既有实现，保留六种工具的调用契约。
files:
  - OPA/OPA-client/common/pyproject.toml
  - OPA/OPA-client/worker/pyproject.toml
  - OPA/OPA-client/gateway/pyproject.toml
  - OPA/OPA-client/gateway/src/opa_gateway_plugins/calendars/__init__.py
  - OPA/OPA-client/gateway/src/opa_gateway_plugins/native_gateway/web_workbench.py
  - OPA/OPA-client/gateway/tests/test_opa_collaboration.py
  - OPA/OPA-client/gateway/tests/test_owner_views.py
  - OPA/OPA-client/gateway/tests/test_personal_runtime.py
  - OPA/OPA-client/gateway/tests/integration/conftest.py
  - OPA/OPA-client/tests/collaboration/test_calendar.py
  - OPA/examples/export_public.py
id: F_20261231_1514_opa-client-migration
---

# OPA Client 及个人工作文件夹示例迁移

## 迁移范围

以 agent-protocol 的 `feature/OAP` 提交 `1efaa43` 为基线，从 OAP-design 的 `main` 提交 `c3292e5` 迁入[客户端](../../../OPA/OPA-client/README.md)和[公开示例](../../../OPA/examples/README.md)。原目录 `OPA-tool` 改为 `OPA-client`。保留三个 Python 发行包、模块导入名、插件清单及工具契约，六种工具与设计契约的差异见[入参说明](../../../OPA/OPA-client/README.md#设计契约与当前模型接口)。

- Worker 装配角色 Skill、授权检查和工具。Gateway 插件提供 OPA Peer 协议适配、个人 Web 登录、秘书会话、审批恢复和工作文件夹绑定。通用 Peer 能力由 Gateway 提供。
- 日历月视图只读取当前账号已绑定工作文件夹的公开操作。没有绑定或月视图时返回 `configured=false`。不读取旧日程库，也不按旧绑定选择外部日历提供方。会议流程和日历工具仍在个人工作文件夹中。
- 公开示例使用导出白名单。测试直接发现应用和 V2 扩展，服务网络夹具从所加载的 Service 检出定位。安装器、手动验收环境、旧宿主补丁测试、历史接口文档及私有演示材料均未迁入。

## 验证与限制

使用 Python 3.12.15、JiuwenSwarm 0.2.11（`c9c4335ee`）及 agent-gateway 的 `feature/OAP`（`b2cdbd1`）。Service 和 Communication 临时从 OAP-design 同版源码加载。核对过三个客户端包的导入位置，均在本次迁移目录下。两端各自选用宿主匹配的 openJiuwen 依赖，按[分组命令](../../../OPA/OPA-client/README.md#依赖与回归测试)执行。

| 范围 | 结果 | 重点 |
| --- | --- | --- |
| `gateway/tests` | 117 项通过，另有 17 个子测试通过 | 应用和 V2 注册、Peer 提供方、本机登录、无头 Chrome 文件选择、月视图过滤和账号隔离 |
| `common/tests worker/tests tests` | 438 项通过 | 工具参数、角色 Skill、权限和审批恢复、Service 分发、会议和预算模板、工作区隔离 |

未使用真实组织中心账号、跨机服务或在线模型，未构建安装包。Service 或通信包更换版本、目录或导出接口后需重跑上述两组用例，确认装配、分发及集成测试夹具仍可用。
