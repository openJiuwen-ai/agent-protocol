# OPA Client 的 Worker 插件

Worker 运行在 JiuwenSwarm Agent Server。主人和秘书共用 `opa-collaboration-extended`，每次请求按可信身份装配角色。Gateway 负责执行与复核，Worker 无需导入 Gateway 插件或 OPA Service。

| 入口 | 作用 |
| --- | --- |
| [清单](src/opa_tool/jiuwenswarm/collaboration/manifest.json) 和 [extended.py](src/opa_tool/jiuwenswarm/collaboration/extended.py) | 声明插件、Rail、工具名称和模型可见的描述。实际入参来自 [Work 参数定义](../common/src/opa_tool_common/collaboration/extended/schema.py)。 |
| [plugin.py](src/opa_tool/jiuwenswarm/collaboration/plugin.py) | `OPARail` 校验本轮授权、加载 Skill、筛选工具。`OPATool` 通过原生 ClientTool 发起请求并恢复调用。 |
| [opa_bindings](src/opa_tool/jiuwenswarm/agent_extensions/opa_bindings/extension.py) 与 [bindings.py](src/opa_tool/collaboration/bindings.py) | 接收 E2A 授权并绑定到本轮请求，供 Rail 和 Tool 共同核验。 |
| [基础 Skill 源文件](skill-source/base.md) 和 [生成器](skill-source/render.py) | 生成主人及秘书的独立说明。工作文件夹提供业务流程、工具和材料。 |

## 启用统一 Work 插件

1. 为 Agent Server 选择独立的宿主配置和数据目录。安装 [Worker 包](pyproject.toml) 和同版 [common 包](../common/pyproject.toml)。当前配套 JiuwenSwarm 0.2.11，业务 Gateway 和 Worker 所用 SDK 见 [Gateway 接入指南](../gateway/GATEWAY_INTEGRATION.md)。
2. 在目标实例的 Python 环境中执行下方命令。确认安装到该实例的插件目录，避免同时启用分角色插件。若同名目录已有不同内容，先备份并核实版本。
3. 使用普通 Work 会话（`agent.work.normal`），启用宿主权限并设 `permissions.mode=auto`。在 0.2.11 的手动模式验证中，插件无法取得所需的根请求绑定。缺少可信绑定时工具会拒绝执行。宿主自动模式不会替主人批准秘书外发。
4. 选择下文的请求绑定方式。在 Gateway 侧启用应用及 V2 事件包。重启后新建 Work 会话验证，普通聊天不需要提前加载业务 Playbook。

```sh
python -m opa_tool.install_owner --collaboration
```

## Gateway 与 Agent Server 分离部署

为每对实例独立生成高熵密钥，通过受信任的进程环境将相同的 `OPA_BINDING_KEY` 注入两端，建议使用 32 个随机字节的十六进制表示。密钥不能写入 Skill、模型输入或仓库。两端使用同一绑定模式。

- **E2A 绑定**　个人 Web 和分离部署使用 `OPA_BINDING_MODE=e2a`，Agent Server 启动前将请求授权扩展的父目录加入 `EXTENSION_DIRS`。在已安装 Worker 包的环境中，可按下例设置。
- **本地绑定**　若未设置 `OPA_BINDING_MODE`，默认值为 `local`。两端使用同一个私有绝对目录 `OPA_BINDING_DIR`，权限为 `0700`。无法提供此类目录权限时使用 E2A 绑定。

```sh
# 两端均设置，OPA_BINDING_KEY 由密钥管理系统注入
export OPA_BINDING_MODE=e2a

# 仅 Agent Server，已有扩展目录时保留原配置
opa_extensions=$(python -c 'from importlib.resources import files; print(files("opa_tool.jiuwenswarm") / "agent_extensions")')
export EXTENSION_DIRS="${EXTENSION_DIRS:+$EXTENSION_DIRS;}$opa_extensions"
```

- 分离模式关闭 `shared_directory_layout`，无需 `OPA_BINDING_DIR`。仍使用固定目标的
  E2A 连接。跨主机应配置有身份验证的 WSS、限制可访问的网络范围、保持两端时钟同步。
  签名提供完整性，不能替代传输加密。无额外回连、消息队列或共享文件系统。
- [Gateway Bindings](../gateway/src/opa_gateway_plugins/collaboration/bindings.py) 给每次 E2A 请求单独签发限时授权，
  绑定会话、请求、角色、身份、委托轮次、权限及请求内容摘要。`BEFORE_CHAT_REQUEST`
  取走并验证授权。Worker 只保留该会话当前授权，在有效期内拒绝同一请求重放。
  未签名、过期、内容不匹配或缺少授权均不能调用 OPA 工具。防重记录在 Worker 内存中。
- 原生审批仍核对宿主卡片。Worker 通过 `chat.tool_update` 回传按调用签名的工具名与参数摘要，
  Gateway 在内部消费，缺失或不匹配时拒绝。不会把审批凭据写入模型参数。
- Gateway 侧的工作区文件工具使用受控本地资源目录，`verify_isolation`
  的工作区参数仍指向该目录。Agent Server 收到不含本地路径的 `project.create`，
  自行创建 Work 项目。会话只使用该次 RPC 返回的目录。两个目录不做文件同步。
  切换部署位置时请使用与目标 Agent Server 配套的状态目录，原主机的会话不会自动迁移。

### 异步 complete 与 E2A 分段查询

模型调用一次 `opa_send`，Gateway 为这次发件分发一次 `ToolRequest`。如果业务处理超过
5 秒，[Gateway 插件](../gateway/src/opa_gateway_plugins/collaboration/continuation.py) 给本批各项回填内部等待凭证。
[OPATool.complete](src/opa_tool/jiuwenswarm/collaboration/plugin.py) 报告进度并异步等待 12 秒，
然后用 `ToolInterruptException` 请求宿主再次发出同名 `chat.client_tool_request`。
每次查询沿用工具调用号，换用新的中断号及单次 `opa_check` 凭证。每次都会有一次新的
E2A 请求和回答，沿用同一业务调用和审批结果，不触发新的模型推理。结果就绪后才返回最终工具消息。

查询仅在当前请求流内查找原批次。调用、参数、凭证、中断号或批次成员异常时停止。
同批快慢调用保持独立鉴权和并发执行，等本批完成后按各自最新中断回填。等待时间不重复计入
秘书活跃预算。5 秒与 12 秒为本版测试参数，网络延迟或宿主调度停顿仍可能使中断失效。
结果在等待期间就绪时要到下一次查询才能返回，多层委托可能叠加延迟。

保留 Service 的业务等待期限，默认 90 秒。Client 对单次 `opa_send` 分发另设 95 秒保护，
同时受上层任务期限约束。只转发 Service 确认的 `pending`，本地分发超时按
`submission_unknown` 处理，禁止自动重发。断线或进程重启不自动恢复原等待点，
已提交的操作不保证能被取消。需要通过已知任务号或任务列表核对实际状态。

## 角色、授权和执行

主人默认可用 `opa_find`、`opa_send`、`opa_task` 和 `opa_close`。秘书默认可用 `opa_reply` 和 `opa_notify`。仅当委托来自主人、允许一跳转问、本地策略与 Service 授权目标有交集且存在配额时，才向秘书开放发起侧工具。工作区工具按资源和角色另外授权。详见[工具清单](../README.md#六种协作工具)和 [scope_for](../gateway/src/opa_gateway_plugins/collaboration/extended/actions.py)。

同一接待关系可复用一个秘书 Session。每次派发都校验当前请求、角色、任务和策略。各任务串行处理，同一轮内的独立工具调用可以并发。即便模型从历史记忆中知道收件人，也必须使用本次已核验的目标和授权。

### 角色 Skill 与业务 Playbook

统一插件仅装配[基础规则](skill-source/base.md)。业务流程和日历由[个人工作文件夹](../../examples/README.md)提供。主人按需通过 `workspace_read(resource_id="catalog")` 取得目录，秘书只收到当前接待可见的摘要。流程与资料不改变授权。

- 主人 Session 通过 JiuwenSwarm 0.2.11 原生 `SkillUseRail` 挂载插件内的 `opa-owner` 目录。
  首轮只展示名称和描述。联系同事、按职责找人、约会、委托或跟进任务时，由模型调用 `skill_tool` 按需读取。
  仅起草和普通问答无需加载。选用 Skill 由模型判断，每次工具调用仍按会话授权校验。
- 秘书 Session 由 OPARail 在首次推理前注入 `opa-secretary` 正文及可信名片指引。
  原生 Skill 目录只保留秘书入口，续轮重新检查范围，重建实例时重新装配。
- 更新 Worker 后重启 Agent Server，使用新的 Work 会话验证。无需将角色 Skill 复制到用户级目录。
  若原生 Skill 机制缺失、入口被禁用或同名 Skill 遮蔽插件入口，主人侧 OPA 工具不可用，普通宿主工具仍可使用。

修改源文件后在本目录运行 `python3 skill-source/render.py`，同步提交
[主人 Skill](src/opa_tool/skills/extended/opa-owner/SKILL.md) 和
[秘书 Skill](src/opa_tool/skills/extended/opa-secretary/SKILL.md)。
`tests/test_skill_sources.py` 核对成品内容、角色隔离及无预装流程。
`tests/test_role_skills.py` 使用原生 Skill Rail 验证装配、目录刷新、角色隔离和卸载。
生成器不接受业务流程列表。

主人发件已受理但未完成时，Skill 指导模型每轮对每个任务补读一次，仅在还有下一页并且游标前进时继续。
读完仍未完成就汇报状态和任务号，下一轮可再查询。此建议不限制不同任务分别补读。
主人侧的 16 轮调用额度按工具批次计算。内部 E2A 等待检查不占用新批次。
达到上限后，OPAHook 保留最后一次结果的回填，本轮不再授予新的 OPA 工具权限。
如果 Worker 仍提交了额外的有效 OPA 工具等待点，按原中断标识回填不可重试的拒绝，不再发给 Service。

Core 接收请求时校验消息有效期 `valid_until`。已受理的请求排队、等待审批和恢复时仍校验任务截止时间、接待关系及授权，不再用消息有效期截断任务。
原调用已结束且审批未被消费时，Web 将失效待办改为只读提示。无法核实执行结果时提示核对，不重放审批或外发。
预约会议时，秘书报出空档并补问具体邀请方案（`ask`）。仅查询空档时可以正式答复（`final`）。若原任务已正式答复空档，主人选时并授权后才可对该人新发具体邀请。

### 本地资源与操作确认

工作文件夹与秘书接待目录独立。Gateway 按身份与批准版本解析资源，模型只能指定标识，不能指定路径或切换账号。
`workspace_read` 按需返回流程或资料。`workspace_tool` 的声明决定是否需要主人原生确认、秘书待办或核验已批准授权。
按[会议预约](../../examples/meeting/README.md)配置个人工具，按[预算问答](../../examples/budget-qa/README.md)配置资料。
普通外发仍走现行权限和审批链。

### 同批工具的并发与隔离

[OPAHook](../gateway/src/opa_gateway_plugins/collaboration/bridge.py) 先按 E2A 来源、Session 和请求号收集本轮中断，
检查各调用的请求号、中断号和工具调用号是否唯一。宿主提供等待清单时，还要逐项核对是否收齐。
[批次检查](../gateway/src/opa_gateway_plugins/collaboration/extended/batch.py) 在分发前识别冲突，其余调用并发执行。
每项分别调用原有的 `dispatch(request, context)`，无新增 Service 接口。结果按原请求和中断标识一次回填，
再按各自的 `chat.tool_result` 确认消费。

| 同一批中的调用 | 处理方式 |
| --- | --- |
| 多次查找、独立任务查询、主人向不同接待关系发件或关闭 | 并发执行。每次独立核对角色、参数、有效策略及相应的发件权限。秘书查询仍按该任务的目标范围过滤。 |
| 同批秘书向不同名片转问 | 无冲突的转问依次完成确认与提交，避免下一条覆盖 Service 尚未消费的决定。每条独立审批。 |
| 同一接待关系的发件、关闭、披露确认相互冲突，或两次提交相同委托 | 冲突调用都返回 `not_permitted`，不提交其中任一条。无关的查询仍可执行。 |
| 同一任务的续答与查询、无任务号的列表查询与发件或关闭 | 拒绝冲突调用，避免把更新中的状态作为稳定快照返回。 |
| 秘书补问或正式回复、工作区写操作与其他调用同批 | 拒绝冲突调用。应在拿到其他结果后由模型决定是否回复。 |
| 原生审批中断与工具请求混批、多个原生中断无法独立恢复、非 OPA 工具混批、标识冲突 | 停止本批，不猜测授权或回填对象。 |

披露审核凭据绑定原生工具调用号、请求、身份和实际参数。原生审批记录按 Session、请求和调用分别存储。
一次披露确认只消费本轮对应目标及冻结内容的凭据。转问名额在提交前按父任务事务预留。
升级时须同步更新 Worker 插件和 Gateway 侧 OPA 扩展，旧格式审核凭据不能放行。

批量回填会等待本批最慢的调用。若宿主原等待点已失效，未确认消费的项目保留为
`delivery_unknown`，不自动重发。已发生的外部操作不会随批次失败回滚。

### 主人发件与续答

主人 Session 发起或续答 `opa_send` 时，OPA 不额外发起模型审核或秘书披露确认。
宿主自身的工具权限设置继续生效。OPARail 校验角色、工具、参数和明确禁止项，
对本次发件生成签名凭据。OPAHook 核对当前策略、目标名片和凭据，参数变动即拒绝。
命中 `deny`、`softdeny` 或需要人工判断的非文本内容时，主人侧没有披露确认通道，停止发送。

- 直接发送纯文本可不配置 `send`。配置非空列表时，限制发件主体、收件人和名片。
  `send[].scope` 保留为策略说明，主人侧不再逐条判断正文语义。自然语言条件依靠主人指令和 Skill，
  因此不能将这段说明当成强制的敏感内容过滤器。
- 新委托通常显式传 `allow_forward=false`。按协议省略时等同于 true。
  允许一跳转问必须有匹配的 `send` 规则且明确设置 `allow_forward: true`。
- 同一任务续答不传 `allow_forward`。只接受已核验的 `needs_input` 或原会话补读到的有效补问，绑定原始请求、补问、
  可选字段提示、实际身份、会话、任务、收件名片和本次补问序号。提交时复核并单次消费。
  该检查能证明对方提出过补问，无法独立判断每个补答字段是否符合主人给出的自然语言条件。
- 新补问覆盖旧记录，任务结束或关系关闭时作废。补问仅保存在 Client 内存中，
  最长到当前登录会话截止或 24 小时，以较早者为准。过期、超过 16 KiB、缺正文或仅有任务状态时拒绝续答。
  投递结果未知时先核实，禁止重用原凭据。
- `CoreAdapter` 仅在原主人会话补读到 `open`、`input_required` 的最后一页时，
  用 Core 已验签的出站记录只读核对最新 `update`、`reply_to`、收件名片和有效期。
  原请求和补问均为纯文本、当前策略仍匹配且 Client 留有同一作用域的发件记录时，才重新建立证据。
  其他会话、任务列表及旧页只能提供查询信息。原请求正文不会随查询结果返回给模型。

### 秘书披露策略与外发确认

在受信任的位置配置主人意图和授权上限。Client 使用 Agent、名片和 `policy_refs` 定位策略。`send[].card` 等配置字段保留名片原名，模型通过同一张卡的 `agent_id` 和 `profile_id` 寻址。示例见[会议接待策略](../../examples/meeting/bob/policy.yaml)。下面是 `profiles` 下的策略片段，部署时替换访客地址。

```yaml
meeting:
  enabled: true
  revision: meeting-v3
  restriction_epoch: 2
  trusted_user_turns:
    - text: 可答复核实过的可用时段。正式承诺须请示，禁止披露客户资料。
  limits: {max_changed_lines: 30}
  disclosure: {semantic: false, deny: [内部密钥], softdeny: [工资], allow_confirm: true}
  reply:
    - to: alice-agent/jiuwen@example.invalid
      types: [ask, final]
      scope: 仅答复或补问本次咨询所需的时间。
```

- 旧 `send[].text` 和 `reply[].text` 需要人工改成业务范围并更新策略版本。发现原文白名单时停止加载，
  防止把一条原文自动扩大为一类授权。`trusted_user_turns[].text` 是主人意图，仍然保留。
- `reply` 按已核验的委托人、名片和 `types` 选择适用说明。`scope` 是业务范围说明，不做正文语义分类。
  配置中的 `trusted_user_turns`、`scope` 及旧的 `semantic: true` 均不能自动批准外发。
- 秘书 `opa_reply` 的补问和正式回复、`opa_send` 的新转问和续答都要先通过角色、任务与目标校验。
  转问还需上游允许、Service 本轮给定的目标、Profile 指定的目标和可用名额。秘书来件不能继续转问。
- [Worker 审核](src/opa_tool/collaboration/extended/review.py) 和 OPAHook 共用[外发内容检查](../common/src/opa_tool_common/collaboration/extended/disclosure.py)。
  上层和 Profile 的规则合并，`deny` 优先且不可人工放行。`softdeny` 和未命中禁止项的内容均签发 `confirm`。
  任一层配置 `allow_confirm: false` 时直接停止。外发不调用原生 AutoReviewer 做语义审核。
- [Gateway 执行器](../gateway/src/opa_gateway_plugins/collaboration/extended/actions.py) 校验签名和当前策略，通过原有 `opa_notify(confirm)`
  请主人查看本轮来件、收件人、名片和拟发正文。主人拒绝后不发送，修订稿须重新请示。批准仅对本次操作有效，
  过期、换任务、参数或策略发生变化都不能复用。已有完全匹配的显式确认可用于一次正式回复或新转问。
  推荐直接调用外发工具，以便一次展示补问字段和续答任务。Service 提交时检查并消费对应的确认。
- 主人对 `opa_notify(ask)` 的回答属于业务事实。回答问题、同意参会、批准本地工具均不能代替外发确认。

#### 外发内容检查

- 对规则和待检查内容的副本执行 Unicode NFKC、大小写折叠，忽略空白和常见零宽格式字符。
  规范化后为空的规则会导致配置校验失败。对不含“的”的四汉字词也检查中间加一个“的”的写法，
  如“内部密钥”和“内部的密钥”。标点、其他字词都保留。该规则不会识别任意同义词，其他别名仍需显式列入原有词表。
- 拼接正文的文本分段检查。结构化内容的业务键和值、数据模型名、补问路径与约束分别使用同一词表。
  不将不同业务字段拼成一个词。收件账号、名片、任务号等由目标权限及任务绑定校验，不参与正文匹配。
- 附件检查文件名和解码后的正文。支持 UTF-8 的 TXT、Markdown、CSV、JSON，文件后缀与媒体类型须匹配。
  JSON 还检查转义解码后的字段。配置了 `deny` 时，无法检查的附件（含 PDF、压缩包、编码异常等）拒绝外发。
  没有硬禁止规则时，非文本片段仍需主人确认。审批卡只显示附件元数据和摘要。
- 秘书拒答应直接使用“抱歉，无法提供该信息。”。若正式回复仅一段纯文本，且整句为“我不能提供〈原始禁止词〉。”，
  原稿仍被禁止，系统只提出上述固定答复，重新检查并明确请主人批准改发。禁止词要与配置原文完全一致。
  补问、转问、显式确认、含其他文字或附件的回复均不做替换。固定答复命中禁止或不允许请示时仍停止。
- 审核凭据绑定检查版本、原始参数及候选拒答。部署时请同时更新 Agent Server 与 Gateway 两侧的 OPA 插件，
  避免新旧版本互相拒绝凭据。无需修改宿主或增加策略字段。

### 秘书工作区和外部共享

Gateway 以组织、Agent 和接待关系 ID 确定独立的 `workspace-<摘要>` 目录。同一关系复用目录，每个任务重新鉴权。
它与 Agent Server 的 Work 项目分开。直达的主人委托才能使用已配置的文件工具。未配置的共享区、路径和动作默认关闭。

下面是隔离测试环境中的宿主权限片段。只合并需要的工具项，保留已有的更严格规则。
宿主将外发工具设为 `allow` 后，秘书仍要完成 OPA 外发确认。若宿主再设为 `ask`，还会有原生工具审批。
`opa_send` 也供主人使用，改动共享配置前须核对主人侧的规则。

```yaml
permissions:
  enabled: true
  mode: auto
  tools:
    opa_reply: allow
    opa_send: allow
    opa_notify: allow
    secretary_read: allow
    secretary_write: ask
    secretary_external: ask
    secretary_command: ask
```

以下是外部管理策略可选的 Profile 资源片段。首次绑定向导不接受此类额外授权。共享根必须是独立的绝对目录，不能包含策略文件、与状态目录重叠或使用链接别名。
工具只接收共享别名和相对路径。文件必须在对应操作列表内，`deny` 可以禁止整段目录。移动还要求目标列入 `write`，且目标不存在。

```yaml
resources:
  read: [slots.txt]
  write: [slots.txt, archived.txt]
  move: [slots.txt]
  delete: [archived.txt]
  deny: [private]
  commands: [line_count, word_count]
  max_changed_lines: 30
  shares:
    team:
      root: /srv/opa/shared/team
      read: [public.txt]
```

- 已授权工作区读取服从原生工具规则。固定的行数、词数统计只读取获准文件。可选的 `unique_line_count` 另经
  [原生审核器](src/opa_tool/jiuwenswarm/collaboration/native_reviewer.py) 评估，拒绝即阻止，无法判断时必须有本次原生批准。
  以上能力不开放通用 Shell 或宿主全部工具。
- 工作区写入、覆盖、删除和移动，以及 `secretary_external` 访问共享区的每次操作均需本次原生批准。
  未收到匹配的原生中断时拒绝执行。旧 `preapproved`、会话授权和模型意见都不能代替批准。
  文件工具依赖安全目录句柄。缺少相关系统能力时拒绝访问。

### 审批恢复与错误处理

| 能力 | 实现及约束 |
| --- | --- |
| 角色与工具 | [统一插件](src/opa_tool/jiuwenswarm/collaboration/plugin.py)按会话选择[角色 Skill](src/opa_tool/skills/extended)，按本轮绑定过滤工具。主人有 find、send、task、close。秘书有 reply、notify。接待上游秘书时仅提供这两项。接待主人时才按标签和名片策略加转问与工作区工具。|
| 补问、续答、转问 | [动作检查](../gateway/src/opa_gateway_plugins/collaboration/extended/actions.py)以完整 Agent 地址和 profile_id 核对目标。补问用 `opa_reply(type="ask")`，收到 needs_input 后在原任务以 `opa_send(task=...)` 续答。核对原卡、状态和目标。主人允许转问时额外校验转问授权。秘书和续答均不可传该选项。一跳转问要求上游为主人，标签为 domain，且符合本轮 Context.targets、名片白名单和父任务配额。配额在提交前占用，结果不明时保留。子任务列表、补读、关闭均核对归属。|
| 主人交互 | [OwnerWeb](../gateway/src/opa_gateway_plugins/collaboration/extended/web.py)校验已认证 WS 及当前绑定。通知只推送空 `opa.owner.changed`。用 snapshot、action、status、grants、revoke 同步，前端在重连后清空旧状态。notice 入库即返回，ask 等待回答，confirm 等待披露确认。收件人、卡、正文、附件改变需重审。|
| 披露 | [OPARail 审核](src/opa_tool/collaboration/extended/review.py)执行规范化字面规则。秘书外发除禁止项外一律请示。OPAHook 检查当前策略和签名凭据，Service 提交时复核主人确认。|
| 原生工具审批 | [OPAHook](../gateway/src/opa_gateway_plugins/collaboration/bridge.py)只处理可信秘书响应流中可与插件工具记录匹配的 permission_interrupt。核对调用号和参数摘要，以原 request_id、interrupt_id、card_id 回填。只回填 allow_once 或 reject。会话授权限策略允许且宿主提供 session_allow 的 `secretary_read` 精确参数，由 Service 保存与撤销。宿主审批与对外披露独立，恢复后核对本次外发并重新签名。|
| 连续审批 | 每次原生审批回复都生成新的 E2A 请求号。连续的原生权限中断沿用宿主最初的根请求号来匹配当前授权。每张卡独立核对工具、调用号、参数和决定。正常工具续轮和新任务不继承该根请求号。 |
| 主人拒绝 | 原生审批通过 `custom_input` 交回说明。显式 `opa_notify(confirm)` 返回 `approved=false` 和可选说明。隐式披露确认被拒时，原秘书工具收到错误 `owner_declined`、`retryable=false` 和可选 `note`。此错误仅供插件内部使用，不改变 Service 接口。原操作不发送，备注不得转发给委托方。秘书可以在授权范围内调整方案后另行申请确认，主人明确要求停止时须停止。 |
| 工作区与附件 | [工作区](../gateway/src/opa_gateway_plugins/collaboration/extended/resources.py)仅处理接待工作区或授权共享区白名单下的 UTF-8 文件，最多 64 KiB。拒绝符号链接和硬链接。每次写入按行差异累计，回改也计入。只提供固定的行数、词数和不重复行数统计。附件仅接收内联 Base64 bytes，核对名称、大小和 SHA-256。拒绝外部 ref。提示词与审批仅展示元数据。|
| 预算 | [Limits](../gateway/src/opa_gateway_plugins/collaboration/extended/limits.py)按任务及主人 UTC 日累计，在 SQLite 中保存。按宿主会话累计量的差值计 Token，等待审批和 Service 的间隔不计 Agent 活跃时长。配置 Token 硬限却无可靠用量时拒绝继续。宿主在模型调用后上报，单次推理可能先超额，超限后阻止后续动作。本地计数不能保证跨实例总限额。|

[Gateway 适配器](../gateway/src/opa_gateway_plugins/collaboration/core_adapter/__init__.py)负责对接 Service。主人待办中「已受理」表示决定已记录，还需等待原工具消费。原调用失效后，旧决定不能转给新的调用。投递状态未知时按原任务核实，保留已执行的外部操作。

## 验证

以下命令从本目录执行。只检查 Skill 源文件和包边界时需要 Python 3.11 及以上版本和 pytest，无需登录组织中心。

```sh
python -m pytest -q tests/test_skill_sources.py ../tests/test_dependencies.py
```

跨端检查使用已配置两端依赖的测试环境，生产运行包仍然分开。使用源码时，把 `OPA_HOST_ROOT` 设为 JiuwenSwarm 检出根目录，`OPA_GATEWAY_ROOT` 设为业务 Gateway 检出根目录。另将 `OPA_SERVICE_ROOT`、`OPA_COMMUNICATION_ROOT` 分别设为包含 `src/` 的服务和通信包根目录。以下为 macOS 和 Linux 示例。

```sh
export PYTHONPATH="$PWD/src:$PWD/../common/src:$PWD/../gateway/src:${OPA_SERVICE_ROOT:?}/src:${OPA_COMMUNICATION_ROOT:?}/src:${OPA_HOST_ROOT:?}:${OPA_GATEWAY_ROOT:?}${PYTHONPATH:+:$PYTHONPATH}"
python -m pytest -q ../tests/collaboration/test_manual_disclosure.py ../tests/collaboration/test_followup_evidence.py
python -m pytest -q ../tests/collaboration/test_continuation.py ../tests/collaboration/test_workspace_permissions.py
```

[双宿主用例](../tests/collaboration/run_hosts.py)另需可启动的测试宿主。`--core` 走实际 CoreAdapter 和 Service Core，组织中心、通信、主人及模型使用测试替身。`--split` 在同机用独立进程和数据目录验证分离模式。真实跨机故障切换、Worker 重启后的未决审批恢复、长期记忆严格隔离和并行任务需要单独验证。
