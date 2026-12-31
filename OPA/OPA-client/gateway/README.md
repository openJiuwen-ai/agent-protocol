# OPA Client 的 Gateway 插件

`openjiuwen-opa-gateway-plugins` 运行在 Gateway 进程中。它把已验证的 Web 身份、Agent Server 连接和 OPA 账号关联起来，管理秘书会话、复核工具调用，并通过 OPA Service 投递任务。宿主负责 Web、E2A 和通用 Peer 能力。

[安装器](../../OPA-installer/README.md)默认使用 `feature/OAP` 的 `b2cdbd121`，Worker 独立使用 SDK `6fe2da369`。准备部署时请按 [Gateway 接入指南](GATEWAY_INTEGRATION.md)选择个人 Web 或固定部署。两者共用 `opa_gateway_plugins.native_gateway.runtime.OPARuntime` 和[统一 Work 插件](../worker/README.md)。

## 入口和加载时机

| 入口 | 谁加载 | 作用 |
| --- | --- | --- |
| [gateway_app/extension.py](src/opa_gateway_plugins/gateway_app/extension.py) | Gateway 应用扩展 | `register_extensions` 为原生协作注册 [NativeApplication](src/opa_gateway_plugins/native_gateway/application.py) 和 Agent Server 客户端。固定部署从配置创建 Runtime。 |
| [web_owner_extension.py](src/opa_gateway_plugins/web_owner_extension.py) | 个人 Web 实例的应用入口 | `LocalOwner` 校验本机浏览器，在 `personal_web` 模式创建 [PersonalLogin](src/opa_gateway_plugins/native_gateway/personal_login.py)。同一实例只加载一个 `opa` 应用入口。 |
| [gateway_v2](src/opa_gateway_plugins/gateway_v2/manifest.json) | Gateway Extensions V2 | `create_extension` 返回 [SecretaryEvents](src/opa_gateway_plugins/native_gateway/events.py)，处理 Web 请求、响应和断开事件。 |
| [owner_ui](src/opa_gateway_plugins/owner_ui) | Gateway Web 应用导航 | 显示 OPA 账号、工作文件夹、秘书会话和日历。父页面通过 [owner-bridge.js](src/opa_gateway_plugins/owner_ui/owner-bridge.js) 转发受支持的请求。 |
| [owner_panel.js](src/opa_gateway_plugins/owner_panel.js) | 个人 Web 主页面 | 显示秘书待办和当前接待，提交主人的回答、批准或拒绝。 |
| [gateway_opa](src/opa_gateway_plugins/gateway_opa/extension.py) 与 [peer](src/opa_gateway_plugins/peer) | 显式配置直连的应用 | 注册 OPA 编解码、身份、目录、密钥和签名提供者。统一 Work 模式使用 Relay。 |

## 登录与会话

1. **验证浏览器。** 本机个人 Web 入口在握手时检查回环来源、Origin 和 `opa_local` Cookie，取得可信的 Web 用户标识。若浏览器缺少该实例的凭据，只复制页面地址无法建立相同身份的连接。
2. **登录组织中心。** 动态登录通过 `opa.session.recover` 提交账号信息。[WebLogin](src/opa_gateway_plugins/native_gateway/web_login.py) 查询默认 Agent、账号版本及可见名片。默认 Agent 已有在线路由时，当前流程拒绝接管。
3. **激活协作。** [PersonalLogin](src/opa_gateway_plugins/native_gateway/personal_login.py) 为该账号建立 [OPARuntime](src/opa_gateway_plugins/native_gateway/runtime.py)，绑定宿主客户端并登录。[PersonalService](src/opa_gateway_plugins/native_gateway/personal.py) 复核账号版本、连接和租约。`userOnline` 与 `agentOnline` 分别表示用户登录和 Agent 就绪，协作需等到 `state=online`。
4. **切换账号。** 动态 Web 请求携带当前登录代次 `epoch`。切换账号后旧页面的操作会被拒绝。会话和项目的归属记录用于过滤其他账号的数据，退出登录不会清空已绑定的个人工作文件夹。

固定部署使用受信任的 Web 身份映射，不能通过切换页面任意更换 OPA 主人。两种部署的配置和登录方法见[接入指南](GATEWAY_INTEGRATION.md)。

## 从工具请求到 Service

| 处理环节 | 对应代码 | 验证内容 |
| --- | --- | --- |
| 连接与授权 | [connection.py](src/opa_gateway_plugins/collaboration/connection.py)、[bindings.py](src/opa_gateway_plugins/collaboration/bindings.py) | 关联当前登录主体、有效 E2A 来源和每次请求的授权。 |
| 秘书接待 | [session_runtime.py](src/opa_gateway_plugins/collaboration/session_runtime.py)、[store.py](src/opa_gateway_plugins/collaboration/store.py) | 按接待关系定位会话，核对当前任务、接待名片、权限和工作区。 |
| 工具执行 | [OPAHook](src/opa_gateway_plugins/collaboration/bridge.py)、[Actions](src/opa_gateway_plugins/collaboration/extended/actions.py) | 按调用核对角色、目标、参数和凭据。对冲突操作拒绝执行，对需请示的外发等待主人决定。 |
| 结果恢复 | [continuation.py](src/opa_gateway_plugins/collaboration/continuation.py) | 慢调用保留原批次，后续中断只查处理结果。提交状态不明时先查任务，避免重复投递。 |
| 服务分发 | [CoreAdapter](src/opa_gateway_plugins/collaboration/core_adapter/__init__.py) | 把 [Client 内部类型](src/opa_gateway_plugins/collaboration/contracts.py)转换为请求字典和可信上下文，调用 `OPAService.dispatch(request, context)`。 |
| Web 待办 | [OwnerWeb](src/opa_gateway_plugins/collaboration/extended/web.py) | 从已认证连接取得主人身份。`opa.owner.changed` 提示页面刷新，具体内容通过 `opa.owner.snapshot` 读取，决定经 `opa.owner.action` 提交。 |

主人批准后，要分别核对决定是否交付、工具是否恢复、任务是否收到回执。发送失败或结果不明时，不凭审批卡消失判断任务完成。秘书提交正式回复后结束本次任务，关闭接待则使用 `opa.owner.close_local`。关闭接待会保留宿主历史。

## 个人 Web 首次绑定

在「OPA → 账号 → 个人工作文件夹」选择工作文件夹和接待权限。选择「仅本人使用」时无需上传策略。启用秘书接待时，选择本人的公开名片，导入一份填写了真实访客地址的策略。字段说明和两套模板见[个人工作文件夹示例](../../examples/README.md)。

[个人工作文件夹向导](src/opa_gateway_plugins/workspace/setup.py)通过 `opa.session.workspace` 处理四种操作。

| 操作 | 行为 |
| --- | --- |
| `list` | 列出部署方提供的示例和当前账号的私有候选目录。浏览器只提交候选标识，不能指定任意本机路径。 |
| `preview` | 核对当前身份、`choice`、名片 `card`、策略文本 `policy` 和资源快照，生成 `approval` 摘要。仅本人使用时名片与策略均为空字符串。预览不会授予权限。 |
| `bind` | 重新核对原参数、登录代次和摘要，将工作文件夹复制到本人目录。秘书策略副本与 `workspace/` 并列，启用后无需重新登录。 |
| `reset` | 本机账号在线且绑定来自个人向导时，状态返回 `workspaceResetVersion`。确认重置时提交 `action=reset`、当前 `epoch` 和 `version=workspaceResetVersion`。 |

重置仅解除当前身份和版本的绑定，撤销该绑定启用的接待策略，保留原副本和历史记录。成功后返回新会话版本及账号状态，旧预览失效。外部管理、账号切换、绑定已变更或任务执行中均不可重置。

[策略校验](src/opa_gateway_plugins/workspace/policy_file.py)只接受一个启用的接待策略，拒绝示例访客地址、额外文件授权和转问授权。多名片策略或共享目录需要外部管理。新绑定不能扩大旧任务和旧审批的权限。秘书正在创建会话或处理旧任务时，等当前轮结束后重新预览。

## 日历月视图

[日历页面](src/opa_gateway_plugins/owner_ui/session.js)调用 `opa.session.view`，传入 `view="calendar"` 和 `month="YYYY-MM"`。[month_view](src/opa_gateway_plugins/native_gateway/owner_views.py)用已验证的账号构造日历身份，交给 [calendar_for](src/opa_gateway_plugins/calendars/__init__.py) 选择来源。

- 配置 `OPA_WORKSPACE_HOME` 时，读取本人已发布的工具目录。月视图需要唯一可见的 `view: month` 操作。Gateway 通过 [public_view](src/opa_gateway_plugins/workspace/actions.py) 读取事件，月视图不会创建会议。
- 未使用工作文件夹时，可通过 `OPA_CALENDAR_BINDINGS` 指定受信任的外部提供方绑定。第三方入口组为 `opa_tool.calendars.v1`。`OPA_CALENDAR_PROVIDER=off` 会关闭日历能力。
- 未提供月视图时返回 `configured=false`。预算示例出现此结果符合预期。会议示例需检查[工具声明](../../examples/meeting/alice/workspace/tools/calendar/tool.yaml)、当前绑定和运行依赖。未配置或读取失败都不能推断为整月有空。

## 工作区操作审批

[工作区授权](src/opa_gateway_plugins/workspace/approval.py)与秘书对外发件确认独立。受邀人可以授权同一方案成约后同步日历，向组织者回复决定和同步结果仍需各自的外发确认。

秘书策略中的 `profiles.<名称>.resources.workspace_timeout_seconds` 控制工作区授权卡的等待时间。默认 900 秒，可设为 1 到 3600 的整数。卡片截止时间同时受任务和会话期限限制。卡片以插件收到点击的时间为准，保存决定前仍要验证任务有效性和工作区版本。

首次等候超时返回 `status=timed_out`。只有 `may_request_once=true` 时可在本轮通过一次 `opa_notify(ask)` 询问本人，问题需含完整操作标识和“重新申请”。本人单独回复“重新申请”后，允许用同一工具和原参数重新核验一次，仍须批准新卡。拒绝、复查条件不满足、再次超时或任务截止时停止。

下表中的反馈只返回本端秘书的 ClientTool。拒绝时沿用 `error.reason=not_permitted` 和 `retryable=false`，由插件提供可选的 `error.code` 及固定 `error.detail`。业务处理步骤由个人 Playbook 定义。服务端协议不变。

| error.code | 含义 |
|---|---|
| `missing_authorization` | 当前任务没有可验证的工作区授权 |
| `approval_declined` | 引用的工作区操作遭本人拒绝。外发拒绝仍使用原有的 `reason=owner_declined` |
| `authorization_expired` | 原操作授权已过期 |
| `receipt_mismatch` | 回复引用的回执与本任务获批方案不符 |
| `retry_stopped` | 当前申请不满足重新申请条件或已用完次数 |
