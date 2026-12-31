# OPA 协作任务服务（OPAService）

OPAService 负责任务分派、目录查询、消息验证、中继传输和主人确认。应用适配器负责向 AgentServer 投递消息、提供用户身份并转发网页端的确认事件。服务可以独立安装，无需安装 Gateway 或 OPATool。

在 OAP-design 仓库根目录运行以下命令。

```powershell
python -m pip install ./OPA-service
```

组织中心（Center）、中继服务（Relay）的连接地址和私有测试证书颁发机构（CA）的配置见[当前服务地址](../local-acceptance/README.md#当前服务地址)。旧版 Gateway 适配器的 REST/ARD 接入方式不支持当前组织中心的 JSON-RPC 契约。

## 服务入口与依赖

- `opa_service.OPAService` 和 `opa_service.service.OPAService` 都提供协作任务服务。创建服务时，必须用关键字参数传入适配器。
- `opa_service.legacy.LegacyOPAService` 接收目录客户端和投递路由器，也可传入注册中心凭据和状态存储。显式调用 `OPAService(directory, router)` 仍会创建旧版实例。
- `opa_service.messaging.OPAMessaging` 接收投递适配器，通过 `OPATransport` 在本机或对等节点之间投递消息。
- 创建 `OPAStateStore` 和 `RegistryCredentials` 时，需明确指定数据库路径和 JSON 加解密回调。状态存储还需要固定的审计密钥。重启后应沿用原密钥，并确保编解码方式兼容。

## 服务边界

- [服务装配](src/opa_service/core/assembly.py) 负责创建目录客户端和选择传输。Relay 直接由服务创建。Direct 由宿主传入 `peer_factory(directory)`，与 `relay` 配置互斥。
- [帧协议](src/opa_service/core/frame.py) 处理 OPA3 帧、签名输入和 RPC 校验。[Gateway Peer 适配器](../OPA-client/gateway/src/opa_gateway_plugins/peer) 负责 SDK 对象、密钥提供者和端口调用。
- Gateway 的网页端、终端界面、工作台和兼容入口见[插件说明](../OPA-client/gateway/README.md)。宿主配套、补丁和部署脚本见[安装器](../OPA-installer/BUILD.md)。升级时同时更新服务与 Gateway 插件，旧版 `opa_service.peer`、`opa_service.core.compat`、`opa_service.web_*`、`opa_service.secretary_view` 导入已移除。

在只安装 `OPA-service[test]` 及其依赖的环境中，从仓库根运行 `python -m pytest OPA-service/tests`。网络测试使用隔离中心和 Relay。Gateway SDK 测试见[接入指南](../OPA-client/gateway/GATEWAY_INTEGRATION.md)。

## 协作任务服务

[OPAService](src/opa_service/core/runtime.py) 管理一个 Gateway 上的协作任务。
宿主提供[执行接口](src/opa_service/core/ports.py)、可信身份、数据加解密回调和稳定的审计密钥。
协作模式通过关键字参数创建服务。使用组织中心和 OPA3 Relay 时也可以按以下方式装配。

```python
import asyncio

from opa_service import Context
from opa_service.core.assembly import build_service

service = build_service(config, host=host, encrypt=encrypt, decrypt=decrypt, audit_key=audit_key)
await service.start()
try:
    identity = await service.dispatch(
        {"type": "login", "credentials": credentials}, Context("login", connection=web_id))
    await asyncio.wait_for(service.transport.connected.wait(), timeout=10)
    agent = identity["agent_id"]
    await service.dispatch({"type": "ready"}, Context("gateway", agent, connection_id))
    caller = Context("e2a", agent, connection_id, session_id, "owner", call_id)
    result = await service.dispatch(
        {"type": "tool", "tool": "opa_send",
         "arguments": {"to": peer, "profile_id": profile_id, "parts": text}},
        caller,
    )
finally:
    await service.stop()
```

- [装配配置](src/opa_service/core/assembly.py) 包括 `gateway_id`、`organization`、`state_directory`、
  `center.base_url`、`relay.url` 和 `agents`。后者以规范 Agent 地址为键，每个 Agent 在
  `profiles` 中按 Profile ID 设置 `enabled`、非空的 `version` 和非负整数 `generation`。
  策略收紧时递增 `generation`，旧策略下的秘书会话不能继续执行。
- 宿主用已认证的连接和会话构造 `Context`。每次重连使用新的业务连接 ID，重试同一调用时沿用原
  `call_id`。秘书还须携带服务下发的任务、请求、Profile 和执行凭据，允许访问的目标由宿主设置。
- `opa_send` 指定收件 Agent 和 Profile。`opa_reply` 发出追问后，原会话可带同一任务 ID
  继续发送。明确答复后任务完成。`opa_task` 可查询历史并同步遗漏事件。`opa_close` 关闭对应会话，
  保留已记录的任务状态。断线与会话关闭分开处理。
- `opa_notify` 支持通知、询问和确认。宿主可通过 `snapshot`、`decision`、`delivery_status`
  分别查询待办、提交决定和查看送达结果。对外披露的确认绑定具体收件人、Profile 和内容。
  宿主通过 `host.authorize` 校验授权，必要时请求主人确认。
- 每个 SQLite 任务库只由一个服务实例写入。收件回执、任务和待执行轮次在同一事务内保存。
  服务重启后只直接执行排队中的请求。已领取的轮次先通过 `host.recover` 查询，状态不明时避免重复执行。
  新任务保存原始卡名以便重启后解析中文等非直接映射的 Profile ID，当前路由和授权仍需重新核验。

### 限额与兼容性

可选的 `limits` 支持子任务数量、并发数、单个发送者并发数、每日任务数、词元（Token）用量和执行时长限制。
每日限额按 UTC 零点重置。启用词元限额时，宿主须在每次推理后调用
`service.record_usage(context, operation_id, tokens)`。缺失用量时暂停受限任务。历史保留期
`retention_seconds` 默认 30 天，清理范围仅限任务库。

新部署使用 `opa-collaboration.sqlite3` 的 `opa_ledger` 表。已有试用版 `opa-v2.sqlite3`
或 `opa_v2` 表时就地复用，同时存在两份数据库或两张任务表会拒绝启动。旧版 Gateway 的
任务记录不自动迁移。显式调用 `OPAService(directory, router)` 或 `LegacyOPAService`
仍使用旧实现。设置 `OPA_DISABLE_LEGACY=1` 可禁止新建旧版服务。

[任务测试](tests/test_service.py) 覆盖轮次恢复、审批、子任务和限额。
[隔离网络测试](tests/test_network.py) 覆盖双端多轮收发、断线后同步和重启恢复。

<a id="skill-命令预授权"></a>

## 技能命令预授权

默认关闭。已认证的 Gateway 按本地策略向主人或秘书提供 `run_skill_command`。模型决定是否调用，OPAService 不解释提问选项、来信业务意图、工具顺序或回复内容。

- 参考[策略测试样例](tests/test_skill_commands.py)。`workspaces` 中每个账号指向自己的数据目录。`revision` 对应本地审核过的原生安装包。旧版 `calendars` 和 `guide` 配置不再启用命令。请重新生成验收环境，勿覆盖已有日历。
- `role`、`owner`、`requester`、`skill` 必须唯一匹配。主人身份来自已认证的 Gateway 映射，秘书的请求人、任务和会话来自收件绑定。模型不能传入身份、凭据、目录、授权或命令行。只允许策略列出的脚本、子命令和参数名。
- `read` 允许调用审核过的只读命令。`confirm` 通过 Gateway 对本次完整参数请求本人审批。`delegated` 只接受同一任务中由 `opa_notify` 签署且与命令完全相同的一次性授权。审批本身不调用命令。授权不跨重启恢复。
- 受信脚本通过标准输入接收 JSON，包含 `command`、`args`、`limits`、`role`、`owner`、`requester`、`request`、`approved`，标准输出返回一个 JSON 对象。业务参数校验、数据最小化和只读访问由受审核的 Skill 命令实现。进程隔离环境变量，不提供操作系统沙箱，也不控制独立的命令行工具。

部署时只给 Gateway 设置 `OPA_SECRETARY_PERMISSIONS`、`OPA_SECRETARY_OWNER`、`OPA_TEST_ORG` 和 `OPA_SECRETARY_SKILL_DIR`，分别指向本地策略、所属账号、组织和审核过的 Skill 安装目录。详见[本机验收](../local-acceptance/README.md#三账号手动预约)。

## 通过组织中心发布中继地址

当前安装方式见[接入指南](../OPA-client/gateway/GATEWAY_INTEGRATION.md)。以下为旧版环境的历史配置。

在 `gateway.opa_local_integration` 设置 `registry_protocol` 为 `jsonrpc`，
`organization_center_url` 填 HTTPS 站点地址，`send.relay_url` 填完整 WSS 地址。
每个实例仅配置一个托管账号，节点名为 `gateway-<账号>`。仅向 Gateway 注入
`OPA_INSTANCE_PASSWORD`，启动时取出后移除。保留 TLS 和主机名校验。
未选择新协议时沿用原有绑定路径。

1. Gateway 取得 Relay 的 `OPA-Route`，通过管理会话核对该账号唯一的 Agent 并退出管理会话。默认遇到在线 Agent 即停止。只有获准接管后才可设置 `replace_binding: true`。查询和发布分两次完成，需避免相同账号并发启动。
2. 通过 [POST /opa/v1/center](../docs/OPA-center/openapi.yaml) 的 `CreateSession` 取得业务会话。
   首次 `ReportHeartbeat` 发布路由与新公钥。通过 `Query` 回读自己的名片，核对 Agent、路由和公钥。
3. `opa_find` 通过业务会话查询在线名片并映射为现有的智能体名片格式。精确查找要求唯一的可见名片和一把有效公钥。收发沿用现有签名 Peer RPC。此模式不启用 OPA3 任务帧。
4. 后续心跳和 `CloseSession` 都签名。重连时重新发布路由。异常终止时须等组织中心租约过期，核实离线后再启动。

### 双实例验收

在 `local-acceptance/config/registry-config.json` 增加 `"registry_protocol": "jsonrpc"`，
配置 HTTPS 站点、Relay、组织、CA 和本地数据目录。按 [本机验收](../local-acceptance/README.md)
准备模型与原生宿主。使用两名已核实离线的专用账号，在 `local-acceptance` 下运行以下命令，
分别按提示输入组织密码。验证同一任务内的请求、追问、补充和答复以及最终的 `completed` 状态。

```powershell
./.venv/Scripts/python.exe scripts/relay_pair.py --alice-gateway-user <账号A> --bob-gateway-user <账号B> --prompt-password --no-web --verify
```

中心契约从仓库内的 OpenAPI 提取。修改契约后在仓库根目录运行
`python OPA-service/scripts/package_contracts.py`，将生成的 `core/contracts.json` 与库一起打包。

## 按配置档案（Profile）查找在线名片

服务端可用已激活、持续续租的 `RegistrySession` 创建只读目录。每个调用方使用自己的业务会话。
组织域和授权范围由可信宿主传入。现有 Gateway 的 `opa_find` 继续使用原有 智能体名片接口。

```python
from opa_service.core.center import ProfileDirectory

directory = ProfileDirectory(session, "example.org")
allowed = (("bob/work@example.org", "loans"),)
page = await directory.find({"exact_match": "bob", "limit": 5}, targets=allowed)
if page["cards"]:
    card = page["cards"][0]
    current = await directory.resolve(card["agent_id"], card["profile_id"], targets=allowed)
```

- `targets=None` 允许访问中心对当前会话可见的全部在线名片，`()` 禁止全部访问。
  元组中的每个元素可为 Agent 地址或一对 `(agent_id, profile_id)`。调用参数不能指定授权范围。
- `exact_match` 对账号、卡名、展示名、职责和技能字段做忽略大小写的完整匹配。
  `intent` 交给中心做语义检索。至少提供其中一项。每页上限为 1 至 100，默认 5。
  目录会跳过过滤后为空的页。若返回 `next_cursor`，下一次查询保留原条件并传入 `cursor`。
- 卡名符合 `[a-z][a-z0-9_-]{0,63}` 且不以 `reg_` 开头时直接用作 Profile ID。
  其余卡名使用 `reg_` 加卡名 UTF-8 字节的 SHA-256 摘要前 60 个十六进制字符。
  投递前用选定的两个 ID 重新解析 `gateway_id` 和 `relay_url`。若名片已不可用，
  `resolve` 会拒绝请求，避免改投同一 Agent 下的其他名片。

## 管理本地智能体的组织中心登录会话

`opa_service.core.center.CenterClient` 供 Gateway 管理业务会话及其在线租约。
在同一个组织内，每个本地账号只配置一个 Agent。中心地址使用完整的 HTTPS 路径
`/opa/v1/center`，Relay 地址使用 WSS，TLS 上下文须启用证书和主机名校验。

1. 调用 `await client.start()`，然后用 `await client.login(credentials, connection)` 登录。
   `credentials` 仅包含 `username` 和 `password`，登录连接 ID 由可信宿主提供。
2. 客户端核对账号和 Agent。已有在线绑定时，只有账号、Agent、路由、租约版本和公钥
   都与本客户端持有的会话一致才允许重新登录。成功时返回 `agent_id` 和 `owner`。
   新会话使用新密钥，旧会话随之关闭。登录本身不会发布 Relay 路由。
3. 在 `finally` 中调用 `await client.stop()` 关闭客户端持有的会话和 HTTP 连接。

### 为当前业务连接发布和续租中继路由

1. 登录成功后，宿主用 `client.attach(agent, connection)` 绑定已认证的业务连接。
   `agent` 取登录返回的 `agent_id`，每次重连使用新的连接 ID。
2. 将 WSS 握手返回的 `OPA-Route` 写入 `client.route`，立即调用
   `await client.heartbeat(agent, connection)`，之后由宿主每 30 秒调用一次。
   首次激活、切换连接或租约版本变化时，客户端回读组织中心，核对账号、Agent、路由、版本和公钥。
3. 使用 `client.is_active(agent, connection)` 检查本地租约状态。换路由、续租失败或租约过期时，
   需再次成功发布或续租。Relay 断开时将 `client.route` 置为 `None`，重连后立即发布新路由。
4. 业务连接断开时调用 `client.detach(agent, connection)` 停止该连接续租。旧连接迟到的断开通知
   和心跳不会影响新连接。解绑只使本地状态失效，中心租约在会话关闭或到期后失效。

## OPA3 签名通信

[opa.py](src/opa_service/core/opa.py) 中的 `WireCodec` 负责 OPA 消息编解码。
`PROTOCOL_VERSION = "opa3"` 标识传输协议，签名前缀使用大写的 `OPA3-`。
Relay 帧使用 `v = 3`，帧内消息的 `opa` 字段仍为 `"2.0"`。

`opa_service.core.relay.RelayTransport` 通过 HTTPS 发布消息，通过 WSS 接收消息。
它与 `CenterClient` 使用同一个 Gateway ID 和 Relay URL。现有 Gateway 补丁仍走原有的 Peer RPC。

1. 用 `gateway_tls` 创建启用主机名校验的 TLS 上下文。先启动中心客户端，再调用
   `await transport.start(receive, page)`。传输层从 WSS 握手取得路由并写入 `client.route`。
   宿主在首次连接和重连时通过 `transport.on_ready` 异步回调为已绑定的 Agent 发布路由，并负责定时续租。
2. 通过 `client.find(sender, arguments, targets)` 查找名片。宿主核对授权后，使用
   `client.resolve(sender, target, True, profile_id)` 重新定位选定名片。已有会话可用
   `resolve_route` 刷新对端路由。传输层在发包前重新核对双方身份、租约与目标地址。
3. `Protocol` 使用有效租约对应的 Ed25519 密钥签名。`WireCodec` 负责在内部 Agent 地址、
   Profile ID 和线上地址、卡名间转换。只有显式启用 `allow_retired_history` 且验证历史消息时
   才允许使用已退役公钥。已撤销公钥始终拒绝。
4. `ping`、`send` 和 `sync` 分别用于探测、投递请求或事件、同步任务。
   传输层校验帧签名、时间窗口、重放和响应关联。回调 `receive` 和 `page` 分别负责验证
   消息与同步授权，宿主通过 `transport.task_cards` 提供原任务的双方卡名。
5. 关闭时先调用 `await transport.stop()`，再调用 `await client.stop()`。

内部消息契约来自 [opa-message-v2.schema.json](schemas/opa-message-v2.schema.json)，
线上传输帧来自 [OPA-relay](../docs/OPA-relay/frame.schema.json)。修改后从仓库根目录运行
`python OPA-service/scripts/package_contracts.py` 重新生成包内契约。
[网络测试](tests/test_network.py) 使用临时证书和本机隔离的中心与 Relay 验证双向 TLS 和传输流程。

## 旧版对等通信

OPAService 通过内置模块 `opa_service.communication` 处理对等节点间的 RPC。安装服务包即可使用。见[通信示例](docs/communication/README.md)。

带签名的 OPA 消息在有效期的起点和终点各允许 3 秒的时钟偏差。中继调试日志会记录发出 RPC 请求的时间戳。如果消息帧超出允许范围，日志会报告 `message_from_future`（消息时间超前）或 `message_expired`（消息已过期）。

### 通过中继服务投递

1. 将 `send.relay_url` 设为组织中心提供的中继服务 WSS 地址。如果中继服务使用私有 CA，还需设置 `send.relay_ca_file`。
2. 每个 Gateway 通过 WSS 订阅消息，并通过托管绑定发布当前连接的租户信息。每次通过 HTTPS 发送消息前，Gateway 都会从收件方的智能体名片中解析完整的租户信息。
3. 对等节点使用账号已有的 Ed25519 消息密钥为 RPC 请求和响应签名。整个 POST 请求体经 UTF-8 编码后不能超过 1 MiB。

### 对等节点直连

不设置 `send.relay_url` 时，可以使用直连模式。即使没有配置 `send.peer_listener`，Gateway 也会启动传输层，支持本机投递和仅由本端发起连接的客户端模式。

| 场景 | 配置要求 |
|---|---|
| 主动建立 WSS 连接 | 使用 `send.peer_ca_file`、`send.peer_cert_file` 和 `send.peer_key_file` 配置出站 TLS 连接。 |
| 监听入站连接 | 在 `send.peer_listener` 下设置 `cert_file`、`key_file` 和 `port`。如果入站客户端证书由其他 CA 签发，另设 `send.peer_listener.ca_file`。 |
| 认证远端账号 | 在 `send.peers` 中为每个远端账号绑定节点和证书指纹。对允许本端主动调用的节点填写 `wss://.../opa/peer` 地址。对只主动发起连接的节点省略地址。 |

### 答复投递与断线恢复

Gateway 根据上述绑定验证对等节点的身份。如果短暂等待结束时答复尚未就绪，收件方会保存签名答复。请求方提供了可连接的地址时，收件方还会尝试反向投递。

请求方将同步意图和游标持久化，重启后继续轮询。无论是本机投递、快速回执、反向投递还是同步补拉，写入答复与推进游标都在同一事务中完成。获取文件仍需由服务层提供处理程序。

## 集成到 Gateway

按[接入 Gateway](../OPA-client/gateway/GATEWAY_INTEGRATION.md)准备 OAP-design 检出、检查并应用补丁，再运行 Gateway 的 OPA 测试。

### 手动审批接入

使用 Gateway 已有的 Web 签名审批和工作台待审批列表。按账号、任务和精确参数核对，确认、拒绝和过期均由原审批通道返回。若工具先返回 `decision=pending`，模型可用完全相同的调用领取决定，不能更换参数。接收方的回复和续问仍由模型决定。

### Gateway 接入补丁

- [固定版本](../OPA-installer/scripts/host_versions.json)为 Jiuwenswarm v0.2.11 与 Gateway `b2cdbd121`，通过[原生 Gateway 协作模式](../OPA-client/gateway/GATEWAY_INTEGRATION.md#原生-gateway-协作模式)加载外置插件。
- 下列补丁行为适用于历史组。
- Gateway 生成、加密并持久化各组织账号的 Ed25519 签名钥。注册中心绑定通过已验证的组织账号发布公钥和接口，复用匹配的绑定，按需续租，并在替换绑定时走显式重绑流程。
- 跨 Gateway 消息使用与当前绑定匹配的签名钥。补丁同时包含真实注册中心绑定入口、测试环境账号配置与受管理签名钥支持。

真实环境以 [local-acceptance 自动验收](../local-acceptance/README.md)为入口。两套真实 WorkSwarm 和真实组织中心就绪后，逐项验证目录查找、跨 Gateway 发送、任务查询、秘书追问和显式关闭。每项最多运行 175 秒。

### 组织中心登录过期与恢复

本机 Web 主动退出时，Gateway 先断开该 Agent 的协作连接，再调用 `CenterClient.logout(agent)`。退出与续租共用同一把锁，移除本地会话和在线标记。已绑定的业务会话使用签名 `CloseSession`。返回 `False` 表示中心未确认，本地凭据仍会清除。

业务会话按组织中心返回的 `sessionExpiresAt` 到期。收到与请求匹配的 `UNAUTHENTICATED` 或本地到期后停止该凭证的续租，等待用户重新登录。明确收到 `LEASE_EXPIRED` 时丢弃已被拒绝的心跳，下一轮携带路由。网络超时或响应无法关联时保留原签名请求以便幂等重试。

在组织中心模式下，`opa_find` 和 `opa_send` 的调用前检查可能返回 `opa_login_required` 或 `opa_reconnecting`。本地任务列表不作为在线依据。登录后沿用原 AgentServer 连接，重新发布并回读确认，再允许远端操作。详见 [本机 Web 登录状态](../OPA-workbench/README.md#jiuwenswarm-本机登录状态)。
