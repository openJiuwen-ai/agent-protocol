# OPA Client

OPA Client 把 JiuwenSwarm 的主人会话和秘书会话接到 OPA Service。主人可以查找同事、委托任务、回答补问和查看进度。秘书按当前接待名片和任务权限处理来件，必要时向本端主人请示。

- **体验协作**　按[首次使用指引](../README.md#第一次使用-opa)注册和登录，再[配置个人工作文件夹和秘书](#示例与权限)。可选[会议预约](../examples/meeting/README.md)或[预算问答](../examples/budget-qa/README.md)。
- **接入宿主**　先看 [Gateway 接入指南](gateway/GATEWAY_INTEGRATION.md)，再按 [Worker 说明](worker/README.md)启用统一 Work 插件。两端需要同版公共包和匹配的请求授权配置。
- **排查问题**　[Gateway 说明](gateway/README.md)列出登录、会话、待办和日历的入口。工具参数以[当前 Work 工具定义](common/src/opa_tool_common/collaboration/extended/schema.py)为准。

## 一次协作如何执行

```mermaid
flowchart TD
    Web["OPA 面板与秘书待办"] <-->|登录、查询、确认| Adapter
    subgraph Worker["JiuwenSwarm Agent Server"]
        Role["主人或秘书 Session"] --> Skill["按角色加载基础 Skill"]
        Skill --> Rail["OPARail 校验本轮权限和工具参数"]
        Rail --> Tool["OPATool / ClientTool"]
    end
    subgraph Gateway["Gateway 插件"]
        Adapter["Web 适配器"] --> Runtime["OPARuntime"]
        Session["SessionRuntime"] -->|创建或复用秘书会话| Role
        Runtime --> Hook["OPAHook 校验调用来源和授权"]
        Hook -->|协作工具| Core["CoreAdapter"]
        Hook -->|已授权的本地资源| Workspace["个人工作文件夹"]
    end
    Tool <-->|E2A 工具中断与恢复| Hook
    Core <-->|dispatch| Service["OPA Service"]
    Service -->|派发来件| Session
```

主人与秘书共用一个 `opa-collaboration-extended` 插件包。Gateway 给每次请求绑定身份、角色和任务范围。一个接待关系可以复用秘书 Session，后续任务仍要重新鉴权。秘书在聊天中生成文字不会自动把内容发给委托方，提交补问或正式答复需要调用 `opa_reply`。

| 目录 | 运行位置 | 职责 |
| --- | --- | --- |
| [common](common/src/opa_tool_common) | 两端 | 校验工具参数和结果、计算授权摘要、检查外发内容。公共包不导入宿主。 |
| [worker](worker/src/opa_tool) | Agent Server | 装配角色 Skill、OPARail 和 OPATool，处理工具中断与恢复。 |
| [gateway](gateway/src/opa_gateway_plugins) | Gateway | 接入应用与 V2 事件、管理会话、复核权限、调用 Service、提供 Web 界面与工作区访问。 |
| [tests](tests) | 测试环境 | [依赖边界](tests/test_dependencies.py)约束运行包之间的导入。[跨端用例](tests/collaboration)覆盖授权、续答、审批与恢复。 |

## 六种协作工具

这些工具由宿主以 ClientTool 提供。模型只能使用当前轮次获准的工具。主人可使用查找、发件、任务查询和关闭协作。秘书通常只可回复和联系本端主人，获准一跳转问时才会增加发起侧工具。

| 工具 | 当前用法 |
| --- | --- |
| `opa_find` | `exact_match` 和 `intent` 至少传一项。按名片返回结果，可传 `limit`（1–100）和 `cursor`，同一个人可能有多张名片。 |
| `opa_send` | 新委托从同一张卡复制 `agent_id` 到 `to`，同时传 `profile_id` 和 `parts`。无转问授权时主人新发显式设 `allow_forward=false`。回答有效补问时传原 `to`、`task` 和 `parts`，可省略原 `profile_id`，不得传 `allow_forward`。 |
| `opa_task` | 用空参数列出任务，或传 `task` 查询详情。`cursor` 为非负整数，分页时必须同时传原 `task`。 |
| `opa_reply` | 秘书用 `type="ask"` 补问委托方，可带 `missing`。正式答复用 `type="final"`（默认）。必填 `content`，目标由当前任务绑定。 |
| `opa_notify` | 必填 `type` 和 `content`。`notice` 知会本端主人，`ask` 获取回答，只有 `confirm` 必须携带 `outbound`。其中 `to` 和 `parts` 必填，发给秘书时还需 `profile_id`，发给主人时省略。 |
| `opa_close` | 按 `to` 和 `profile_id` 关闭当前发起会话与指定名片的协作。仅完成一项任务时无需关闭整段协作。 |

例如，`opa_find` 选中的卡返回 `agent_id="bob/jiuwen@example.invalid"`、`profile_id="budget"`，主人要求核对预算且不允许转问。模型初次调用 `opa_send` 的参数为

```json
{"to":"bob/jiuwen@example.invalid","profile_id":"budget","parts":"请核对预算余额。","allow_forward":false}
```

如果直接收到补问，或在原会话用 `opa_task` 补读到有效补问，取得所需信息后再调用 `opa_send`。下面的 `tsk_demo` 代表上次返回的真实任务号。

```json
{"to":"bob/jiuwen@example.invalid","task":"tsk_demo","parts":"请按本年度已入账支出的口径核对。"}
```

仅收到受理回执时，先保留任务号并查询进度。正式答复后有新事项，再发起新任务。请勿将 `display_name` 当作 `profile_id`，也不要把完整名片对象传给 `to`。

## 设计契约与当前模型接口

[设计分支的工具契约](https://gitcode.com/jack_ricky/OAP-design/blob/4e270699890362d659e9cc48821526c6ef4ffdff/specs/opa-api.schema.json)定义协议字段。当前 [OPATool](worker/src/opa_tool/jiuwenswarm/collaboration/plugin.py) 用 [PARAMS 和 check](common/src/opa_tool_common/collaboration/extended/schema.py) 声明并校验模型入参。六种工具的名称和顶层必填字段一致，调用时还要注意以下差别。

| 范围 | 当前 Work 实现 |
| --- | --- |
| `opa_find` | 游标须含非空白字符。返回给模型的卡片[只保留公开业务字段](gateway/src/opa_gateway_plugins/collaboration/core_adapter/directory.py)，不含 `gateway_id` 和 `relay_url`。 |
| `opa_send` | 设计中的可选字段 `ext`、`note`、`valid_until` 未开放给模型。`wait_ms` 在两边均不属于当前入参，等待由插件和 Service 管理。 |
| `opa_reply`、`opa_send`、`opa_notify` 的内容片段 | 数组限 1–64 项。文本须含非空白字符。设计允许文件使用 `bytes` 或 `ref`，当前只接受内联 `bytes` 并校验长度和摘要。通过格式检查后仍需满足角色和外发规则。 |
| `opa_notify(confirm)` | 设计要求 `outbound.parts` 为片段数组。模型也可传非空白文本，[适配器](gateway/src/opa_gateway_plugins/collaboration/core_adapter/directory.py)会将文本转成数组交给 Service。 |

`opa_task` 和 `opa_close` 按上表的设计入参调用。`workspace_*` 和 `secretary_*` 属于本地辅助工具，单独按资源授权。

## 示例与权限

基础 Skill 随插件提供。每个人分别绑定自己的业务流程（Playbook）、资料和工具。工作文件夹决定本人和秘书能使用哪些资源，接待策略决定秘书接待谁、可在什么范围内回复。

### 选择工作文件夹和接待权限

首次登录个人 Web 后，在「OPA → 账号 → 个人工作文件夹」点击「选择工作文件夹」。使用[现成示例](../examples/README.md)时，直接选择本人的角色目录。使用自己的文件时，先按下一节准备好目录。

| 你的需求 | 「接待权限」怎么选 | 「权限配置文件」怎么填 |
| --- | --- | --- |
| 自己查找同事、发起委托、查询任务或回答有效补问 | 仅本人使用，不启用接待策略 | 无需上传。即使角色目录中有 `policy.yaml`，也不会自动启用它 |
| 还需要秘书代表自己接待同事 | 同时启用秘书接待 · 本人的名片名 | 单独选择已填好身份和授权范围的 `policy.yaml` 副本 |

### 准备自己的工作文件夹

展开「使用自己的工作文件夹」，在页面显示的导入目录下放入 `my-work/workspace/`。再点「选择工作文件夹」刷新列表，选择「个人/my-work」。权限文件放在 `workspace/` 外，启用接待时单独选择。

```text
my-work/
├── policy.yaml           仅启用秘书接待时需要
└── workspace/
    ├── workspace.yaml    必需，列出资源、工具和可用角色
    ├── playbooks/        可选，按任务读取的办事步骤
    ├── materials/        可选，允许相应角色读取的资料
    └── tools/            可选，工具声明和实现
```

- **资源清单**　参考[会议清单](../examples/meeting/bob/workspace/workspace.yaml)或[预算清单](../examples/budget-qa/bob/workspace/workspace.yaml)编写 `workspace.yaml`。在 `resources` 中逐项登记，`kind` 填 `playbook` 或 `material`，`id` 和 `description` 写清名称和用途，`file` 填相对 `workspace/` 的文件路径。`roles` 填 `owner`（本人）、`secretary`（秘书）或两者。
- **秘书的 Playbook**　在 `playbooks/` 中新建 Markdown 文件，写清何时使用、可查哪些资料、何时补问或请本人确认、怎样判断完成。参照[会议秘书流程](../examples/meeting/bob/workspace/playbooks/meeting-secretary.md)，在清单中为这份流程设置 `roles: [secretary]`。基础 Skill 按任务读取，读取流程本身不会增加权限。只核对资料时可以不设 Playbook。
- **工具**　在清单的 `tools` 中引用 `tools/<工具名>/tool.yaml`，由它声明各操作的角色、确认方式和实现入口。以[日历工具](../examples/meeting/bob/workspace/tools/calendar/tool.yaml)为例，查空档、创建会议和同步日历分别授权。只加入自己核实过的工具。

### 配置秘书接待策略

仅本人使用时可跳过本节。需要接待时，将[会议策略](../examples/meeting/bob/policy.yaml)或[预算策略](../examples/budget-qa/bob/policy.yaml)复制到本机私有位置，按[权限填写对照表](../examples/README.md#接待方怎样填写策略)修改副本。

1. 将 `profiles.<策略名>.reply[].to` 换成允许来访的同事地址，核对允许的回复类型（`ask` 补问、`final` 正式回复）、`scope` 业务范围和 `disclosure` 披露限制。
2. 核对本人发件用的 `send`。页面「接待权限」选择**本人名片**，模板中 `send[].card` 填**对方名片原名**。不要把口令、密钥或未授权资料放入工作文件夹。
3. 在「权限配置文件」中选择修改后的副本。向导只支持一个启用的接待策略。多策略或转问授权请按[外部管理说明](../examples/README.md#外部管理策略或手工发布)配置。

### 预览并确认绑定

点击「预览绑定内容」，核对当前身份、本人和秘书各自可读的资源、可用工具、接待名片及访客。确认无误后点击「确认初始化并绑定」，记下页面显示的个人副本路径。

- **仅本人使用**　账号页显示「个人工作文件夹已绑定」和「尚未配置接待策略」即为正常。
- **启用秘书接待**　确认显示「接待策略已启用」。新任务立即生效，无需重新登录。秘书外发先检查禁止规则，再由主人确认。批准工作区操作和批准外发分别生效。
- **工作区审批**　操作的审批方式由工具声明和当前授权共同决定。超时处理和错误码见 [Gateway 工作区审批](gateway/README.md#工作区操作审批)。权限细节见 [Worker 说明](worker/README.md)。

绑定后使用个人副本，退出再登录会沿用已有绑定。修改示例源文件不会更新个人副本。切换用例或修改流程、工具、权限时，先结束在途任务，再按[工作文件夹管理说明](../examples/README.md#外部管理策略或手工发布)处理原绑定。

## 依赖与回归测试

三个 Python 包要求 Python 3.11 及以上版本。运行 Worker 时准备 [common](common/pyproject.toml)、[worker](worker/pyproject.toml) 和 JiuwenSwarm。运行 Gateway 时准备 [common](common/pyproject.toml)、[gateway](gateway/pyproject.toml)、Agent Gateway，以及独立提供的 `openjiuwen-opa-service` 和 `new-opa-communication`。目录名为 `OPA-client`，导入名仍为 `opa_tool_common`、`opa_tool` 和 `opa_gateway_plugins`。

从本目录执行以下命令。仅检查 Skill 和包边界需要 pytest，无需登录组织中心。

```sh
python -m pytest -q worker/tests/test_skill_sources.py tests/test_dependencies.py
```

完整回归需要两套已安装各自宿主依赖的 Python 环境，均需 pytest 和 pytest-asyncio。两端使用的 openJiuwen 版本可能不同。Gateway 的集成测试使用同一份 Service 源码的 `tests/fixtures/network.py` 构造本地网络。跨端测试还需 Worker 环境能导入 Gateway 插件依赖（含 QuickJS）和 Service、通信包。浏览器用例需要 Playwright 和 Chromium，可用 `OPA_TEST_CHROME` 指定浏览器路径。

在 macOS 或 Linux 下，将 `OPA_SERVICE_ROOT`、`OPA_COMMUNICATION_ROOT` 设为各包所在目录，`OPA_GATEWAY_ROOT`、`OPA_HOST_ROOT` 指向 Gateway 和 JiuwenSwarm 源码根目录。`GATEWAY_PYTHON` 和 `WORKER_PYTHON` 分别指向对应环境的解释器。以下设置只影响本次命令。

```sh
client="$PWD/common/src:$PWD/worker/src:$PWD/gateway/src"
deps="${OPA_SERVICE_ROOT:?}/src:${OPA_COMMUNICATION_ROOT:?}/src:${OPA_GATEWAY_ROOT:?}"
PYTHONPATH="$client:$deps" OPA_NATIVE_SDK_TEST=1 "${GATEWAY_PYTHON:?}" -m pytest --rootdir=. -q gateway/tests
PYTHONPATH="$client:$deps:${OPA_HOST_ROOT:?}" "${WORKER_PYTHON:?}" -m pytest --rootdir=. -q common/tests worker/tests tests
```

回归覆盖工具校验、会话隔离、审批恢复、本地 Web、工作文件夹、日历和公开示例。网络、模型和账号使用隔离的测试环境或替身。真实组织中心、多机收发和真人审批需单独验收。
