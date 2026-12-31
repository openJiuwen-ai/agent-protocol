# 个人工作文件夹示例

每人选择一个角色，用自己的组织账号、Agent 和公开名片复现流程。`alice`、`bob`、`carol` 仅用于区分示例目录。保留自己的真实身份和职责，无需注册同名账号。

| 用例 | 发起方选「仅本人使用」 | 接待方选「同时启用秘书接待」 | 验收重点 |
| --- | --- | --- | --- |
| [会议预约](meeting/README.md) | `meeting/alice` | `meeting/bob`、`meeting/carol` | 按角色读取会议流程，确认参会，核对三方日历和同步回执 |
| [预算问答](budget-qa/README.md) | `budget-qa/alice` | `budget-qa/bob` | 从本人授权的汇总表读取数据，批准后回复，无需会议流程或日历 |

表中的路径就是「工作文件夹」下拉框里的选项。例如，仓库中的 `meeting/bob/workspace/workspace.yaml` 对应页面上的 `meeting/bob`。**先选目录，再单独决定是否接待来件。** 即使角色目录里有 `policy.yaml`，向导也只会使用你在「权限配置文件」中明确选择的副本。

## 每台机器的准备

需要已接通组织中心、Relay、模型和 OPA Service 的个人 Web 环境。先确认 JiuwenSwarm 0.2.11 的 Work 会话已加载 OPA 统一插件，Gateway 已启用 OPA 面板及个人工作文件夹向导。每人从自己的受信浏览器进入「OPA → 账号」，登录并确认 Agent 在线。请勿让同一账号同时在多个实例登录。

**开始前互相确认三项信息。** 发起人把自己的 Agent 短名、公开名片原名和组织域名告诉接待方。接待方在组织中心「我的资料」核对本人的助手名和名片，确保名片已公开、已启用，职责能被发起人搜到。登录账号、Agent 短名、名片原名、名片展示名可能各不相同。

### 在账号页绑定

1. 打开「个人工作文件夹」，点击「选择工作文件夹」，按上表选择本人的角色目录。若列表里没有示例，可展开「使用自己的工作文件夹」，把所需角色的整个 `workspace/` 复制到页面所示目录下的 `my-role/workspace/`，刷新后选择 `个人/my-role`。目录中应直接包含 `workspace.yaml`。
2. **仅发起委托**　选择「仅本人使用，不启用接待策略」。无需上传 `policy.yaml`。主人可发起委托、查询任务，并在原会话回答直接收到或补读到的有效补问。此选项不启用秘书接待或转问授权。
3. **需要秘书接待**　将本人的 `policy.yaml` 复制到私有位置，按下表替换占位值。保持它和 `workspace/` 分开。在「接待权限」选择「同时启用秘书接待」下的本人名片，在「权限配置文件」中选择修改后的副本。
4. 点击「预览绑定内容」，对照用例中的角色表核对资源、工具、访客及收发范围。只预览不会生效。点击「确认初始化并绑定」后，记下「已绑定个人副本」显示的路径。无需重新登录，发起人新建 Work 会话，按用例说明开始验证。

### 接待方怎样填写策略

会议模板见 [bob](meeting/bob/policy.yaml) 和 [carol](meeting/carol/policy.yaml)，预算模板见 [bob](budget-qa/bob/policy.yaml)。接待方要填的是本次实际协作双方的资料。以接待方 `bob`、发起方 `alice` 为例。

| 文件字段 | 应填的值 |
| --- | --- |
| `send[].agent` | 接待方本人的 Agent 短名，与当前登录身份一致 |
| `send[].to` | 发起方的 Agent 短名，每个允许的目标单独一项 |
| `send[].card` | 发起方实际公开的名片原名，由发起方核对 |
| `profiles.<策略名>.reply[].to` | 允许接待的发起方公开地址，格式为 `<发起方 Agent 短名>/jiuwen@<当前组织域名>` |

**怎样区分地址和名片？** 假设发起方的 Agent 短名是 `organizer`，名片原名是 `project-office`，接待方自己的 Agent 短名是 `advisor`。使用官方站时，接待方保留模板原有结构，将 `send` 中的 `agent`、`to`、`card` 分别改为 `advisor`、`organizer`、`project-office`，将 `reply` 中的 `to` 改为 `organizer/jiuwen@<组织域名>`。把 `<组织域名>` 替换为 `opa-ioa.com`，不带协议、端口或路径。这些名字仅说明填法，使用时换成实际值。

页面「接待权限」选**本人的**公开名片，策略中 `send[].card` 填**发起方的**名片原名。预览中的「主人外发」与「接待」是不同方向。模型发件时会使用查找结果中的完整 `agent_id` 和 `profile_id`，不需要用户把它们填进 `send[].card`。

向导接受一份不超过 64 KiB 的 YAML 文件，只支持一个启用的策略。会议用 `meeting`，预算用 `budget-qa`。保留示例的授权范围，勿将真实身份、口令或审批凭据提交到仓库。`scope` 描述业务用途，秘书外发仍需主人确认。使用多个接待策略、共享目录或转问授权时，采用外部管理方式。

### 绑定后检查

- **账号页状态**　双方都应看到「个人工作文件夹已绑定」。发起方选「仅本人使用」后显示「尚未配置接待策略」是预期结果。接待方还要看到「接待策略已启用」，向导只对新任务启用新权限。
- **预览报错**　若提示「文件仍含示例地址」，检查每条 `reply[].to`，再核对 `send` 中的占位值。若提示 `send.agent` 不匹配，检查是否误填了组织登录账号或对方的 Agent。保存后重新选择文件并预览。
- **未出现选择入口**　向导用于首次绑定。退出再登录不会清空绑定。先看当前账号的绑定和策略状态，再检查部署方是否启用了向导或已指定外部账号配置。
- **会议日历**　从 OPA 面板查看月视图。首次使用的日历可以没有事件。未配置月视图或读取失败时，应检查是否选中了会议工作文件夹，以及日历工具是否启用。
- **预算材料**　账号页向导创建个人副本后，修改本人已绑定副本中的汇总表。修改示例源文件或原先上传的策略文件不会自动更新副本。

## 外部管理策略或手工发布

本节供部署方使用。已经在账号页完成绑定的用户可以跳过。手工发布工作文件夹和配置秘书策略是两个步骤。

1. 将角色目录复制到本人管理的私有位置，保留并列的 `policy.yaml` 和 `workspace/`。仅把 `workspace/` 作为资源目录。策略文件、Gateway 状态目录、秘书接待目录和模型项目分别存放。
2. 需要秘书接待时，按上表修改策略。个人 Web 在 `gateway.opa_local_integration.account_file` 中指定账号配置文件的绝对路径。以内部账号地址 `<账号>/<Agent 短名>@<组织域名>` 为键，`userRevision` 使用组织中心的账号版本。`policy_refs` 把本人的名片原名映射到策略名。固定部署的 `service_config.policy_refs` 还需要在名片映射外加一层本人 Agent 短名。修改策略时更新 `revision`，收窄权限时递增 `restriction_epoch`。
3. 在 Gateway 的 Python 环境中确认已安装插件及 PyYAML、jsonschema、quickjs-ng。将 `OPA_WORKSPACE_HOME` 指向 Gateway 实例使用的私有状态目录，使用绝对路径。macOS、Linux 只允许本人访问，Windows 使用本人专属权限。不要为同一实例另建无关的状态目录。
4. 进入本人的角色目录，运行 `inspect`，核对清单、流程和工具代码，记录输出的 `Approval digest`。确认后执行 `bind`，再用 `status` 检查绑定。仅本人使用时省略 `--card` 和 `--visitor`。

个人 Web 外部账号配置的结构示例为

```json
{
  "bob-account/bob-agent@example.invalid": {
    "userRevision": "REV",
    "policy_file": "/example/bob/policy.yaml",
    "policy_refs": {"bob-card": "meeting"}
  }
}
```

以下命令使用占位值。先将目录、组织、账号、Agent 和名片换成本人实际值，将 `REV` 换成账号版本，`DIGEST` 换成刚核对过的摘要。`--visitor` 可重复指定，每次填写一名真实访客的公开地址。

**macOS / Linux**

~~~sh
export OPA_WORKSPACE_HOME="$HOME/.opa-private-example"
mkdir -m 700 -p "$OPA_WORKSPACE_HOME"
python -m opa_gateway_plugins.workspace inspect --folder "$PWD/workspace"
python -m opa_gateway_plugins.workspace bind --folder "$PWD/workspace" --approve DIGEST --org example.invalid --username bob-account --agent bob-agent --revision REV --card bob-card --visitor alice-agent/jiuwen@example.invalid
python -m opa_gateway_plugins.workspace status --org example.invalid --username bob-account --agent bob-agent --revision REV
~~~

PowerShell 使用同一组参数。

~~~powershell
$env:OPA_WORKSPACE_HOME = Join-Path $HOME ".opa-private-example"
New-Item -ItemType Directory -Path $env:OPA_WORKSPACE_HOME -Force | Out-Null
$folder = (Resolve-Path .\workspace).Path
python -m opa_gateway_plugins.workspace inspect --folder $folder
python -m opa_gateway_plugins.workspace bind --folder $folder --approve DIGEST --org example.invalid --username bob-account --agent bob-agent --revision REV --card bob-card --visitor alice-agent/jiuwen@example.invalid
python -m opa_gateway_plugins.workspace status --org example.invalid --username bob-account --agent bob-agent --revision REV
~~~

使用相同身份参数，将 `status` 换成 `revoke` 可撤销绑定并保留本地数据。重新发布会更换版本，旧授权不能复用。先结束在途任务再切换用例。

## 验证边界

工作文件夹未绑定时，基础协作仍可使用。模型按标识读取获准的资源，不接收真实路径。已发布的普通资料按批准的位置实时读取，修改流程、清单或工具程序须重新检查并绑定。个人日历数据由 Gateway 单独保存。公开示例不包含真实身份、密钥、历史日程及录屏脚本。
