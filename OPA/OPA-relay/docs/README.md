# OPA-relay 消息转发设计

林悦和孙岚的电脑都只能主动出网。两台 Gateway 各自连接转发站收件。林悦查到名片“孙岚的信贷秘书”后，用卡上的连接号向指定转发站发一次 HTTPS POST，孙岚的 Gateway 从 WebSocket 收件。受理回执和业务答复沿反方向各发一次 POST。

[站点 OpenAPI](openapi.yaml) · [帧与投递](帧与投递.md) · [组织中心寻址](../../OPA-center/docs/README.md#routing)

## 1. 组件与职责

站点使用[随附的 Nginx 配置](../opa-relay.conf)。Gateway 通过组织中心的 `POST /opa/v1/center` 发布地址和查询名片。Nginx + Nchan 按连接号转发原文，不解析用户、秘书、任务或签名。

```mermaid
flowchart TB
    G["Gateway<br/>建连、发件、验签和分派"]
    C["OPA-center<br/>账号、Agent、名片、绑定和公钥"]
    S["OPA-relay<br/>按连接号推送到订阅频道的 WSS"]
    G -->|心跳、查卡| C
    G -->|WSS 订阅、HTTPS 发布| S
    S -->|WSS 推送| G
    subgraph OPS["OPA-relay 部署与联调"]
        I["install-deps.sh<br/>安装和检查 Nchan"]
        D["deploy.py<br/>部署、验证和恢复"]
        F["opa-relay.conf<br/>站点配置模板"]
        T["tests/check_relay.py<br/>检查收发和重连"]
    end
    I -.->|准备依赖| S
    F -.->|读取模板| D
    D -.->|加载配置| S
    T -.->|联调| S
    classDef actor fill:#fff3e5,stroke:#da924a,color:#85440f
    classDef file fill:#e6f7f3,stroke:#55ab99,color:#18675c
    class G,C actor
    class I,D,F,T file
    style S fill:#f5f7fa,stroke:#506574,color:#253b46
    style OPS fill:#edf3ff,stroke:#87a9d8,color:#365e9b
```

橙色为外部组件，灰色为运行中的转发站，蓝色为 `OPA-relay/` 目录，青绿色为文件。实线表示业务通信，虚线表示部署与联调。两端 Gateway 的角色相同，图中合并显示。

### 对外接口

| 操作 | Gateway 调用 | 站点返回 |
|---|---|---|
| 建立收件连接 `relaySubscribe` | `GET /opa/v1/relay`，升级至 WSS | `101` 和本次连接号 `OPA-Route` |
| 投递到对端 `relayPublish` | `POST /opa/v1/relay/{route}`，使用 HTTPS | `201` 有订阅者，`202` 无订阅者 |

### 运行时分工

- **组织中心**维护用户、Agent 和秘书名片（Profile）。默认采用[开放模式](../../OPA-center/docs/目录与权限.md#comparison)，每个账号至多 1 个 Agent，同一个 Agent 可有多张名片。登录、重连和换机都沿用已有 Agent。每张名片沿用所属 Agent 的当前地址。
- **Gateway** 按账号隔离会话、密钥和心跳，按 Agent 分派消息，按名片核对接待权限。个人端直连自己的 Gateway，云端由 Access Proxy 选机并保持会话。
- **转发站**只维护内存频道，不保存离线消息。同一 Gateway 内的 Agent 可以本地直投，仍须验签、核权和去重。

## 2. 用例与接口

### 2.1 孙岚的个人助手上线、重连和退出

孙岚[自助注册](../../OPA-center/docs/README.md#manage)时已创建默认助手 `sunlan-work`。Gateway B [登录](../../OPA-center/docs/README.md#binding)时只提交以下 `CreateSession.params`，中心返回 `agents=["sunlan-work"]`。显式指定两个不同助手或其他账号的助手时返回 `FORBIDDEN`。未指定助手且没有默认助手时返回 `NO_DEFAULT`。登录失败时无需建立收件连接。

```json
{"username":"hdsunlan","password":"<密码>"}
```

```mermaid
sequenceDiagram
    participant B as 孙岚的 Gateway B
    participant N as OPA-relay
    participant C as 组织中心
    B->>C: 01 登录默认助手<br/>CreateSession
    C-->>B: purpose=binding，返回待激活 Bearer
    B->>B: 02 准备执行端和用户密钥
    B->>N: 03 建立收件连接<br/>GET /opa/v1/relay
    N-->>B: 101 OPA-Route = rB
    break 首次发布前放弃上线
        B->>C: 03a 取消本次登录<br/>CloseSession 空参数
        C-->>B: agents = []，原绑定不变
    end
    B->>C: 04 发布 sunlan-work 的路由和公钥<br/>ReportHeartbeat seq=1, route=rB, publicKeys
    C-->>B: agents、bindingVersion、expiresAt、kids
    B->>C: 05 一次续租<br/>ReportHeartbeat seq=2, sig
    C-->>B: agents、bindingVersion、expiresAt、kids
    B->>B: 06 断网后暂停收发和续租
    B->>N: 07 重新订阅<br/>GET /opa/v1/relay
    N-->>B: 101 OPA-Route = rC
    B->>C: 08 发布新连接号<br/>ReportHeartbeat seq=3, route=rC, sig
    C-->>B: agents、bindingVersion、expiresAt、kids
    B->>C: 09 停止接单并退出<br/>CloseSession seq=4, sig
    C-->>B: agents = []
    opt 连接已无使用者
        B->>N: 10 释放连接<br/>WebSocket Close
    end
```

**01–03a 准备和取消。** `rB`、`rC` 代指[握手返回的连接号](#handshake)。待激活 Bearer 最长有效 120 秒，只能首次发布或用 `CloseSession({})` 取消。04 结果未知时，若已决定取消、原连接断开或执行端失效，先发 03a。若返回 `INVALID_STATE` 则按[已激活流程](../../OPA-center/docs/绑定与密钥.md#login)处理。

**04–05 发布与续租。** 首次 [ReportHeartbeat](../../OPA-center/docs/README.md#binding) 的 `publicKeys` 是公钥字符串数组。日常续租只传 `seq,sig`。心跳返回 `agents,bindingVersion,expiresAt,kids`。心跳和激活后的退出共用递增的 `seq`，重连和换钥都不重置。

**防止迟到响应恢复旧地址。** 同一会话串行操作。通过 RPC `id` 关联本地会话、方法和 `seq`，只应用当前未决操作的一次有效响应。重试产生的重复响应或旧会话响应均丢弃。心跳仅接受与登录一致的助手名。详见[顺序与重试](../../OPA-center/docs/绑定与密钥.md#retry)。

**06–08 重连与换钥。** 断线立即暂停收发和续租。若心跳或退出尚未确认，先按[未决操作的恢复规则](../../OPA-center/docs/绑定与密钥.md#lease-retry)处理。禁止用原序号改传新地址。未决请求含已失效地址时不重发，确认由本机接管后重新登录。仅在没有未决操作、会话和密钥仍有效时，[重新订阅](../../OPA-center/docs/examples/rpc.md#binding)取得 `rC`，用 `seq,route,sig` 更新连接号，中心确认新绑定后再恢复收发。单独换钥时提交 `seq,publicKeys,sig`，用切换前的私钥签名。Gateway 自动生成、保管和轮换用户密钥。设备间无需复制私钥。

**09–10 退出。** Gateway 先停止接单，再用 `CloseSession` 传 `seq,sig`，省略 `agents` 退出当前业务会话。收到 `{"agents":[]}` 后确认已撤址。没有其他会话使用这条 WSS 时才断开连接。断网不能撤址时等待租约失效。管理会话退出仍返回 `{"closed":true}`，不影响业务租约。

**账号变更。** 本人或管理员按权限[改密、冻结或注销账号](../../OPA-center/docs/绑定与密钥.md#management)后，中心使该账号的所有会话失效并撤销绑定。Gateway 获知后停止该账号的收发。只隐藏或停用名片不撤销助手的绑定。

**换机。** 孙岚在新设备[登录并首次发布](../../OPA-center/docs/README.md#recovery)成功后，旧会话再续租会收到 `BINDING_REPLACED`。旧端停止收发，不自动抢回助手。

### 2.2 林悦联系孙岚的信贷秘书

林悦（`hdlinyue`）的 `linyue-work` 已选定“孙岚的信贷秘书”。该卡属于 `sunlan-work`。外帧按 Agent 分派，请求用卡名指定接待秘书。下图使用重连前的 `rB`，林悦的连接号为 `rA`。以下按回执先到的顺序演示，省略回程 POST 的状态码。

```mermaid
sequenceDiagram
    participant A as 林悦的 Gateway A
    participant N as OPA-relay
    participant B as 孙岚的 Gateway B
    participant C as 组织中心
    A->>C: 01a 确认能回信<br/>Query profile 按本人 Agent 或来源卡名查
    C-->>A: 本人在线名片和当前绑定
    break 没有可用回程
        A->>A: 停止发件
    end
    A->>N: 01b 投递请求 opa.send<br/>POST /opa/v1/relay/rB
    par 发布状态
        N-->>A: 02 发布时有订阅者<br/>HTTP 201
    and 在线转发
        N->>B: 03 收件<br/>WSS 文本消息
    end
    par 04a 反查发件人
        alt 主人发起
            B->>C: Query agent 按 linyue-work 查
        else 秘书转问
            B->>C: Query profile 按来源卡名查
        end
        C-->>B: 来源账号、绑定、公钥和回程连接号
    and 04b 核对接待卡
        B->>C: Query profile 按孙岚的信贷秘书查
        C-->>B: result.items 含本人接待卡，停用或离线时为空
    end
    B->>B: 核对双方绑定、签名、可见性与执行权限
    break 核验失败
        B->>B: 停止，不发受理回执
    end
    B->>B: 去重并持久受理
    B->>N: 05 返回受理回执<br/>POST /opa/v1/relay/rA
    N-->>A: 06 推送回执<br/>WSS 文本消息
    A->>C: 并行 Query 本人收件绑定和孙岚的信贷秘书
    C-->>A: 两项当前绑定和验签公钥
    A->>A: 校验通过才更新受理状态
    B->>C: 07a 核对本人信贷卡仍可回复<br/>Query profile
    C-->>B: 当前绑定和可见性
    break 当前绑定或发送权限已失效
        B->>B: 停止发件，不改投其他名片
    end
    B->>N: 07b 发送业务答复 opa.event<br/>POST /opa/v1/relay/rA
    N-->>A: 08 推送答复<br/>WSS 文本消息
    A->>C: 09 答复单独核验<br/>再次并行 Query 本人收件绑定和原接待卡
    C-->>A: 两项当前绑定和验签公钥
    A->>A: 校验通过且匹配原请求才交付一次
```

**01 发件前查回程。** 林悦本人发件时，可先按上次核验通过的公开卡名实时查本人名片。未知卡名或该卡已不可用，再按 `filter.agent="linyue-work"` 找一张公开卡。秘书转问始终按 `filter.name` 查原来源卡。见[发件自查](帧与投递.md#lookup)。

**04–05 收件和回执。** 孙岚用自己的业务会话[并行查两项](帧与投递.md#inbound)。04a 取来源公钥和回程，04b 核对本人接待卡及当前绑定。跨账号要求接待卡 `visible=true`。验签、核权并持久受理后，直接复用本帧核验结果回执。

**06–09 核对回执和答复。** 孙岚异步答复前再次检查本人接待卡和绑定。回程地址仍有效时可复用。图中林悦先收回执、稍后收答复，各自并行查两端。两帧均已排队且条件相同时可[合并实时查询](帧与投递.md#inbound)，无需等待下一帧。

**02 判断发布结果。** 图中为发布时有订阅者的分支。`202` 和投递不明分别按[恢复时序](../../OPA-center/docs/用例核对.md#sync)处理。若 `sunlan-work` 换机时旧 WSS 尚未断开，向旧号发件依然可能得到 `201`。站点只报告[发布瞬间的订阅状态](https://nchan.io/#publishing-messages)。由可信回执或匹配原消息的答复确认受理。

| 观察结果 | 调用方处理 |
|---|---|
| `201` | 带 RPC `id` 的请求等待可验证的响应，回执和通知不等回执 |
| `202` | 无订阅者。站点不会补发，按[恢复规则](帧与投递.md#recovery)处理，回执不主动重发 |
| `400 / 404 / 405` | 分别检查握手与子协议、路径与连接号格式、HTTP 方法 |
| `413 / 415` | 分别检查完整正文大小、媒体类型和内容编码。修正前不重试 |
| 发出后超时、断连或服务异常 | 工作请求先查证原消息是否受理，不盲目再发 |

## 3. 数据格式

<a id="handshake"></a>

### 3.1 握手和连接号

向 `wss://opa-ioa.com:9001/opa/v1/relay` 发起标准 WebSocket 握手，省略 `Sec-WebSocket-Protocol`。订阅方无法指定频道。只在 `101` 响应中读取唯一的 `OPA-Route`，格式为 `r-` 加 32 个小写十六进制字符。缺失、重复或格式不符时关连接，不发布。下例只列业务相关头。

```http
HTTP/1.1 101 Switching Protocols
OPA-Route: r-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
```

<a id="delivery"></a>

### 3.2 POST 地址和正文

[Query](../../OPA-center/docs/examples/rpc.md#resolve) 指定 `resource="profile"` 时，从 `result.items` 选择[在线名片](../../OPA-center/docs/搜索与名片.md#online)。本例按 `filter.name` 精确查卡，以下是响应的 `result`。`route` 只有连接号。

```json
{
  "items": [
    {
      "name": "孙岚的信贷秘书",
      "displayName": "信贷咨询",
      "description": "负责北京海淀区信贷业务",
      "skills": [],
      "username": "hdsunlan",
      "agent": "sunlan-work",
      "route": "r-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "bindingVersion": 1,
      "expiresAt": "2026-12-21T02:01:30Z",
      "keys": [{"kid":"kb1","publicKey":"MCowBQYDK2VwAyEADB9zI4ekYf9ZviyWCIIKWNMQr0N83qGckXAP1GCj8RY"}]
    }
  ]
}
```

核对 Agent、绑定版本和租约，按握手格式校验连接号。用组织配置的可信 HTTPS 站点拼接 `/opa/v1/relay/{route}`，禁止重定向，不传组织中心凭据。以下命令在本目录运行，固定时间的样例只演示传输。联调须用真实连接号和新签名。

```sh
curl --cacert ../../OPA-center/deploy/opa-ioa-ca.crt -sS -o /dev/null -w 'HTTP %{http_code}\n' \
  -H 'Content-Type: application/json' --data-binary @examples/request.json \
  'https://opa-ioa.com:9001/opa/v1/relay/r-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
```

每次 POST 携带一条 UTF-8 JSON 帧，含签名最多 1 MiB（1,048,576 字节）。`Content-Type` 为 `application/json`，可带 `charset=utf-8`。省略 `Content-Encoding` 或取 `identity`。成功推送时，收件连接收到一条保留原文的 WSS 文本消息。

### 3.3 帧与回包

| 步骤 | POST 正文 | 接收方处理 |
|---|---|---|
| 01b、03 | [请求](examples/request.json) · `opa.send` | 核验目标及发件人，持久受理后回执 |
| 05、06 | [回执](examples/receipt.json) · `ReceiptEvent` | 匹配原 RPC 和消息号，更新受理状态 |
| 07b–09 | [答复](examples/reply.json) · `opa.event` | 按 `reply_to` 关联原请求，按任务和事件序号去重 |

详见[帧字段、签名输入和恢复规则](帧与投递.md)及[帧 Schema](frame.schema.json)。

## 4. 部署与联调

部署前可按[离线检查](../../OPA-center/docs/用例核对.md#contracts)核对两份契约和三份转发帧。Gateway 的 RPC 地址和签名 `aud` 都取 Center 的 `publicUrl`，即 `https://opa-ioa.com:9000/opa/v1/center`。组织域为 `opa-ioa.com`，不含端口。

1. **部署站点。** 复用 [部署脚本与说明](../README.md)。每个组织入口的 GET 和 POST 必须到达同一 Nchan 实例，不能在独立内存频道间轮询。站点每 30 秒发送 WebSocket ping，Gateway 应回复 pong。站点不缓存离线消息。
2. **验证服务端身份。** 按[单向 TLS 与私有测试 CA](../../OPA-center/docs/README.md#tls)配置服务端证书链和私钥，检查 [Nginx 有效配置](https://nginx.org/en/docs/http/ngx_http_ssl_module.html#ssl_verify_client)保持 `ssl_verify_client off`。Gateway 校验证书链和主机名，失败即终止连接。
3. **验证传输。** 从仓库根目录使用装有 `websockets==16.0` 的 Python 环境执行[联调脚本](../tests/check_relay.py)。`--ca` 指向项目的[私有测试 CA 公共证书](../../OPA-center/deploy/opa-ioa-ca.crt)。

```sh
python3 OPA/OPA-relay/tests/check_relay.py wss://opa-ioa.com:9001/opa/v1/relay --ca OPA/OPA-center/deploy/opa-ioa-ca.crt
```

脚本检查双向发布、频道隔离、错误状态、大小边界、重连换号和旧号 `202`。使用开放模式测试实例时，还可运行[双端签名联调](../../OPA-center/README.md#gateway)，同时验证注册、在线查询、签名帧和注销。历史结果见[双端验收记录](../../OPA-center/deploy/验收记录.md)。另用两个 Gateway 验证以下场景。

- 单个 Agent 换机后旧 WSS 仍有订阅者。旧端不能再受理、续答、关闭、补读、取文件或交付回信。
- 本人没有公开来源，或转问秘书只有其他卡公开时，跨账号请求不发出。目标刚隐藏时，持旧地址仍不能接单。
- 重复心跳响应不恢复已撤销的绑定。答复先于回执到达时只交付一次。关闭先于首个请求到达时，迟到请求不能重新接单。

**联调边界。** 两端 Gateway 必须同步采用本目录的[收发字段](帧与投递.md)和签名规则，包括 `opa.ping` 的 `node`、补读的 `after_peer_seq`、补读和取文件所需的 `auth`。OpenAPI 操作名为 `relaySubscribe` 和 `relayPublish`。两条 HTTP 路径、`OPA-Route` 响应头和转发配置沿用现有约定。

**安全边界。** 知道连接号且能访问站点的调用方都可发布。站点不认证来源 Gateway，中心无法证明上报人持有该连接。签名能检出伪造，不能阻止站点或错投连接读到明文。部署时须限制站点访问和日志可见范围。
