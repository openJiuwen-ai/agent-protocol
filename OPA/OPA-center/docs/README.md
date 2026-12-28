# OPA-center 组织中心设计

**默认采用开放模式。用户可自助注册并管理本人账号，一个账号最多一个 Agent，同一 Agent 可有多张名片。** 一张 Profile 对应一位秘书的 [OPA 名片](搜索与名片.md#online)。名片带当前路由和公钥，跨账号发件还要确认对方能回信。

[个人场景](#opa) · [企业场景](企业场景.md) · [两种模式权限对照](目录与权限.md#comparison) · [切换与覆盖](目录与权限.md#config) · [7 个方法](#api) · [三类数据](#formats) · [OpenAPI](openapi.yaml) · [错误处理](examples/rpc.md#checks)

## 1. 目录与模块职责

| 对象 | 组织内唯一标识 | 职责 |
|---|---|---|
| User | `username` | 账号、权限、默认 Agent 和用户公钥。同名重新开户会分配新的 `userRevision` |
| Agent | `name` | 归属一个 User。维护在线状态、路由和当前可用的用户公钥 |
| Profile | `name` | 归属一个 Agent。记录展示名、职责、技能和接待状态。业务查询直接带出当前绑定 |

个人注册时，组织中心同时创建 User、默认 Agent 和首张 Profile。**换设备、换密钥、改名片都沿用原 Agent。** 开放模式和监管模式下，每个账号都至多有一个 Agent，同一 Agent 可有多张名片。Profile 不登录，不单独发心跳或保管私钥。

两套预设共用[同一套权限检查](目录与权限.md#grants)。管理员均可开户、授权和管理所有账号。[监管模式](企业场景.md)关闭自助注册，默认只允许员工修改本人展示名和已有名片的资料。名片启停和公开范围可分别授权。管理员也可[先开户再建助手](企业场景.md#standalone)。

[字段定义与原方案对照](字段对照.md) · [模块分工](#architecture) · [目录与权限](目录与权限.md) · [查询与名片](搜索与名片.md) · [会话与密钥](绑定与密钥.md) · [消息转发](../../OPA-relay/docs/README.md)

<a id="architecture"></a>

### 模块分工与事务边界

![OPA-center 模块与调用方向](figures/architecture.svg)

浏览器、管理后端和 Gateway 共用 `POST /opa/v1/center`。浏览器另用 `GET /opa/v1/center/` 加载管理页。下表链接到 [Rust 源码](../src/)。

| 模块 | 职责与调用关系 |
|---|---|
| [`http.rs`](../src/http.rs) · [`ui/web.rs`](../src/ui/web.rs) | HTTP 入口校验来源、解析 JSON-RPC 并提取凭据。管理页按会话和生效策略显示操作，提交时服务端重新核权 |
| [`rpc.rs`](../src/rpc.rs) | 分派请求、登录和管理退出。按当前账号代次、角色与授权校验会话，控制读写事务 |
| [`catalog.rs`](../src/catalog.rs) | 处理账号、助手和名片的增删改。核对归属、数量、默认助手及版本。改密、冻结或注销时调用绑定模块撤销会话与地址 |
| [`query.rs`](../src/query.rs) | 同一快照内确定可见范围、过滤、排序和分页。在线状态和历史公钥由绑定模块提供，[语义模型](../src/discovery/semantic.rs)提供检索分值 |
| [`binding.rs`](../src/binding.rs) | 处理业务登录、心跳、业务退出和撤钥。维护助手绑定、租约、签名序号与公钥授权区间 |
| [`policy.rs`](../src/policy.rs) | 启动时展开并校验预设。运行时按身份、归属和实际提交的字段核对[写权限](目录与权限.md#grants)，不读数据库 |
| [`storage.rs`](../src/storage.rs) | 打开 SQLite 库，校验并保存生效策略，提供连接与事务上下文，定期清理过期会话和更新向量索引 |

**一次写入只有一个提交点。** `rpc.rs` 开启写事务，各模块使用同一连接。以 [`Create user`](../src/catalog/create.rs) 为例，自助注册检查注册开关，管理员开户逐项核权。账号、内嵌助手、首卡和适用的重试记录一起提交。任一步失败都不留下部分目录。管理会话中明确拒绝的创建请求只保留[拒绝记录](目录与权限.md#create-retry)。

**组件边界。** Gateway 使用中心返回的绑定和公钥核对收发双方，负责业务授权、验签及任务账本。OPA-relay 只按连接号投递。中心不调用转发站验证连接，也不经手业务消息。见[消息投递流程](../../OPA-relay/docs/README.md#delivery)。

<a id="opa"></a>

## 2. 个人场景用例（默认）

孙岚希望让同事按职责找到自己的信贷秘书。首次上线只需 **注册 → 业务登录 → 订阅收件 → 首次心跳**。管理登录只在维护资料时需要。

| 谁在操作 | 步骤 |
|---|---|
| 运维首次部署 | [2.1 启动开放模式](#deploy) |
| 孙岚首次上线 | [2-01 注册](#manage)时带上职责 → [3-01 至 3-03 上线](#binding)，无需先登录管理页 |
| 孙岚事后改卡 | [2-02 至 2-04](#manage) 仅在需要时执行，2-05 演示拒绝创建第二个助手 |
| 孙岚管理本人账号 | [2-06 至 2-11](#self-service) 分别演示管理第二张名片、修改密码和注销 |
| 林悦与孙岚 | 从 3-03 直接进入 [2.4 找人和收发](#routing)，保持在线 |
| 孙岚更换电脑 | 从 3-04 转到 [2.5 换机换钥](#recovery)，跳过重连与退出 |
| 孙岚重连或退出 | 断线后执行 [3-05 重连](#reconnect)。正常退出直接用下一序号执行 3-06，再按需关闭连接 |

`2-01` 表示 2.2 节第 01 步。图下可展开或跳转到同 `id` 的请求和响应。组织中心的所有方法共用 `POST /opa/v1/center`（OpenAPI 操作名 `centerRpc`），请求使用 JSON-RPC 2.0。注册不带会话凭据，登录按账号密码认证。管理页使用 `Cookie: opa_session=<会话>`，Gateway 使用 `Authorization: Bearer <令牌>`。见[请求头与公钥](examples/rpc.md#keys)和[超时处理](#retry-guide)。

<a id="deploy"></a>
<a id="tls"></a>

### 2.1 部署并启动开放模式

组织中心与 OPA-relay（Nginx + Nchan）分别部署，默认单向 TLS。Gateway 校验服务名和证书链，无需客户端证书。

**项目联调**　打开[注册与管理页](https://opa-ioa.com:9000/opa/v1/center/)。[组织中心](../README.md#gateway)和[中继客户端](../../OPA-relay/client/README.md)使用同一份[私有测试 CA 公共证书](../deploy/opa-ioa-ca.crt)，使用前向运维核实指纹。项目暂未启用公网 CA。实际部署用[服务器配置](../deploy/center.production.yaml)。下文配置和[报文样例](examples/rpc.md)中 `*.bank.example` 是占位域名。联调时替换为下表地址，并用包含端口的中心地址重新生成控制签名。

| 用途 | 项目地址 |
|---|---|
| 中心 RPC 和签名 `aud` | `https://opa-ioa.com:9000/opa/v1/center` |
| 中继收件 | `wss://opa-ioa.com:9001/opa/v1/relay` |
| 中继发件 | `https://opa-ioa.com:9001/opa/v1/relay/{route}` |

```mermaid
sequenceDiagram
    actor O as 运维
    participant R as 组织中心
    O->>R: 01 放置配置、证书、密钥、口令与本地模型
    O->>R: 02 用配置文件启动服务
    R->>R: 初始化或打开数据库，加载模型和名片索引
    R-->>O: HTTPS 就绪
```

**1-01　准备 [center.yaml](center.yaml) 及依赖文件**

准备可写的数据目录、只允许服务账号读取的密钥和口令文件。服务端证书须覆盖入口域名。`publicUrl` 也是 Gateway 生成控制签名时使用的中心地址。

```yaml
listen: "0.0.0.0:443"
publicUrl: https://center.bank.example/opa/v1/center
database: /var/lib/opa/center.db
permission:
  preset: open
discovery:
  modelDir: models/zh-static-v1
  cursorKeyFile: /run/secrets/opa-cursor
tls:
  certFile: /etc/opa/center-chain.pem
  keyFile: /etc/opa/center-key.pem
bootstrap:
  username: admin
  passwordFile: /run/secrets/opa-admin
```

相对路径以[配置文件所在目录](../src/config.rs)为准。`modelDir` 默认使用随包部署的本地中文模型 `models/zh-static-v1/vectors.bin`。`cursorKeyFile` 指向服务独享的 32 字节随机密钥文件，用于校验翻页游标和生成管理会话的创建请求摘要。模型暂不可用时仍可登录、维护目录和用 `filter` 查找，只有语义查询返回 [SEMANTIC_UNAVAILABLE](examples/rpc.md#checks)。

**1-02　按配置启动，等待 HTTPS 入口就绪**

```sh
./opa-center --config ./center.yaml
```

新库省略 `permission` 时默认采用 `open`。本章沿用开放模式的默认配置。首次启动时 `bootstrap` 只创建运维管理员，初值为 `role="admin"`、`enabled=true`、`permissions=[]`、`defaultAgent=null`。其写权限来自 `adminPermissions`。初始化成功后可移除口令文件。管理员无需登录或审批，HTTPS 就绪后孙岚即可注册。已有库不重复初始化。证书、游标密钥或数据库初始化失败时不开放服务。

**保留数据升级**　示例路径仅供新部署。需要保留原数据时，先停写并备份原库，确认 `database` 指向已有文件。仅旧版 `accounts` 表结构使用 `./opa-center --config ./center.yaml --migrate`，迁移成功后去掉 `--migrate` 再启动。已有三层目录的库在启动时校验并迁移权限。切换入口后重新登录，更新管理 Cookie 路径和控制签名的 `aud`，旧心跳不能重放。

**切换预设**　运维在 `permission.preset` 选择开放模式 `open` 或监管模式 `regulated`，需要时只覆盖个别项，重启后生效。已有库省略整个 `permission` 时沿用上次生效策略。旧库升级与存量检查见[配置规则](目录与权限.md#config)。[企业部署示例](企业场景.md#deploy)

<a id="manage"></a>

### 2.2 自助注册，修改自己的名片

[个人注册页](目录与权限.md#page-context)可预填助手名和卡名，孙岚确认名称并设置账号密码。已知职责时在 01 的 `params.data.agent.profile` 中一并填写 `displayName` 和 `description`，随后直接[业务登录](#binding)。例如 `{"name":"孙岚的信贷秘书","displayName":"信贷咨询","description":"负责北京海淀区信贷业务"}`。下图演示另一种情况，孙岚先注册，稍后再补充职责。

```mermaid
sequenceDiagram
    actor S as 孙岚
    participant M as 注册和管理页
    participant R as 组织中心
    S->>M: 填写账号、密码、助手名和卡名
    M->>R: 01 自助注册 · Create user（无凭据）
    R-->>M: 账号、开户代次与账号版本
    opt 稍后编辑名片
        M->>R: 02 本人登录 · CreateSession
        R-->>M: 本人管理 Cookie
        M->>R: 03 按卡名查离线名片 · Query profile
        R-->>M: 本人名片和单卡版本
        S->>M: 填写标题和信贷职责
        M->>R: 04 提交资料与单卡版本 · Update profile
        R-->>M: 新的单卡版本
        opt 验证个人账号的助手数量限制
            M->>R: 05 尝试创建第二个助手 · Create agent
            R-->>M: FORBIDDEN，原助手已占用唯一名额
        end
        opt 在原助手下增加第二张名片
            M->>R: 06 创建名片 · Create profile
            R-->>M: 新卡版本，停用且私有
            M->>R: 07 启用并公开第二张卡 · Update profile
            R-->>M: 新卡版本，仍共用原助手
        end
    end
```

<details>
<summary>01　自助注册 · 不带 Cookie 或 Bearer</summary>

**2-01　注册账号，同时创建默认助手和首卡**

```json
{
  "jsonrpc": "2.0",
  "id": "2-01",
  "method": "Create",
  "params": {
    "resource": "user",
    "data": {
      "username": "hdsunlan",
      "password": "<密码>",
      "displayName": "孙岚",
      "agent": {
        "name": "sunlan-work",
        "profile": {
          "name": "孙岚的信贷秘书"
        }
      }
    }
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "2-01",
  "result": {"username":"hdsunlan","userRevision":"usr-sunlan-1","revision":"rev-uA1"}
}
```

中心设置 `role=user`、`defaultAgent=sunlan-work`，按开放模式授予[14 项本人写权限](目录与权限.md#comparison)，首卡启用并默认公开。三个名称中任一冲突则整次回滚。注册成功不签发会话。此处的 `revision` 属于账号，不能用它改卡。

</details>

<details>
<summary>02–04　本人管理登录，查询并编辑尚未上线的名片</summary>

**2-02　孙岚登录管理页，响应设置本人 Cookie**

```json
{
  "jsonrpc":"2.0","id":"2-02","method":"CreateSession",
  "params":{"username":"hdsunlan","password":"<密码>","purpose":"management"}
}
```

```http
Set-Cookie: opa_session=<孙岚的会话>; Path=/opa/v1/center; Secure; HttpOnly; SameSite=Strict
```

```json
{"jsonrpc":"2.0","id":"2-02","result":{"purpose":"management"}}
```

**2-03　用本人 Cookie 取得首卡版本**

```json
{
  "jsonrpc":"2.0","id":"2-03","method":"Query",
  "params":{"resource":"profile","filter":{"name":"孙岚的信贷秘书"}}
}
```

```json
{
  "jsonrpc":"2.0",
  "id":"2-03",
  "result":{
    "items":[{
      "name":"孙岚的信贷秘书",
      "displayName":"孙岚的信贷秘书",
      "description":"",
      "skills":[],
      "username":"hdsunlan",
      "agent":"sunlan-work",
      "enabled":true,
      "visible":true,
      "semanticOptIn":false,
      "route":null,
      "revision":"rev-pC7"
    }]
  }
}
```

**2-04　更新名片标题和职责，同时开启语义检索**

```json
{
  "jsonrpc":"2.0",
  "id":"2-04",
  "method":"Update",
  "params":{
    "resource":"profile",
    "filter":{"name":"孙岚的信贷秘书"},
    "revision":"rev-pC7",
    "patch":{
      "displayName":"信贷咨询",
      "description":"负责北京海淀区信贷业务",
      "semanticOptIn":true
    }
  }
}
```

```json
{"jsonrpc":"2.0","id":"2-04","result":{"name":"孙岚的信贷秘书","revision":"rev-pC8"}}
```

[名片标题、职责、技能和接待设置](目录与权限.md#write)都可以改，卡名和所属助手保持不变。开放模式下，孙岚和管理员都能用各自的管理 Cookie 修改这张名片。其他普通用户提交返回 `FORBIDDEN`。若另一人或另一窗口已先保存，旧版本返回 `REVISION_CONFLICT`，重读并核对后再提交。改卡也会更新父助手和账号版本。

</details>

**隐藏、停用或删除名片前**，先核对该助手是否还有可用的公开回程。隐藏后，其他账号的业务查询看不到这张卡。停用或删除还会停止该卡接单。若这是最后一张公开可用卡，管理页应提示跨账号发件、补读、取文件和关闭协作将受影响。恢复时启用并公开一张卡，确认助手在线后按原参与者和任务授权重新核验。[回程核对](../../OPA-relay/docs/帧与投递.md#lookup)

<details>
<summary>05　拒绝新增第二个 Agent · 即使原助手尚未上线</summary>

**2-05　用 2-02 的管理 Cookie 和 2-01 的开户代次验证权限，跳过改卡也能验证**

```json
{
  "jsonrpc":"2.0","id":"2-05","method":"Create",
  "params":{
    "resource":"agent",
    "data":{"username":"hdsunlan","userRevision":"usr-sunlan-1","name":"sunlan-lab"}
  }
}
```

```json
{
  "jsonrpc":"2.0","id":"2-05",
  "error":{"code":-32003,"message":"没有执行此操作的权限","data":{"errorCode":"FORBIDDEN"}}
}
```

孙岚和管理员都有 `agent.create`，但同一账号不能再建第二个助手。监管模式[同样拒绝](企业场景.md#manage)。下线、冻结或删卡不释放名额。删除唯一助手后，`defaultAgent=null`，原账号仍可管理登录。此时可用原开户代次和未使用过的名字建助手，新助手自动成为默认项。

</details>

<a id="self-service"></a>

#### 本人管理多张名片、修改密码或注销

下面是可选分支。孙岚使用 2-02 的管理 Cookie，不得修改 `role` 或 `permissions`。继续 [2.3 上线](#binding)时跳过改密和注销。

<details>
<summary>06–08　保留原助手，创建、启用并删除第二张名片</summary>

**2-06　孙岚在 `sunlan-work` 下创建第二张卡**。与 2-05 相比，此处的资源是 `profile`，不增加助手数量。独立新建的名片初始停用且默认私有。

```json
{"jsonrpc":"2.0","id":"2-06","method":"Create","params":{"resource":"profile","data":{"agent":"sunlan-work","name":"孙岚的资料秘书","description":"整理信贷材料"}}}
```

```json
{"jsonrpc":"2.0","id":"2-06","result":{"name":"孙岚的资料秘书","revision":"rev-pD1"}}
```

**2-07　配置接待策略后启用并公开**。本次同时核对 `profile.setEnabled` 和 `profile.setVisibility`。两张卡共用原助手的路由和密钥，不需要第二次业务登录或额外心跳。

```json
{"jsonrpc":"2.0","id":"2-07","method":"Update","params":{"resource":"profile","filter":{"name":"孙岚的资料秘书"},"revision":"rev-pD1","patch":{"enabled":true,"visible":true}}}
```

```json
{"jsonrpc":"2.0","id":"2-07","result":{"name":"孙岚的资料秘书","revision":"rev-pD2"}}
```

**2-08　删除第二张卡**。首卡及其版本不变，父助手和账号版本更新。

```json
{"jsonrpc":"2.0","id":"2-08","method":"Delete","params":{"resource":"profile","filter":{"name":"孙岚的资料秘书"},"revision":"rev-pD2"}}
```

```json
{"jsonrpc":"2.0","id":"2-08","result":{"name":"孙岚的资料秘书"}}
```

</details>

<details>
<summary>09–11　读取本人账号，分别演示改密和注销</summary>

**2-09　读取本人账号及最新版本**。以下两个写操作都从这次查询独立开始。界面展示目标和影响范围，确认后才提交。本人改密、冻结或注销时在 `params.currentPassword` 传当前密码。管理员处理其他账号不传此字段。

```json
{"jsonrpc":"2.0","id":"2-09","method":"Query","params":{"resource":"user","filter":{"username":"hdsunlan"}}}
```

```json
{
  "jsonrpc":"2.0","id":"2-09","result":{"items":[{
    "username":"hdsunlan","displayName":"孙岚","role":"user","enabled":true,
    "defaultAgent":"sunlan-work","userRevision":"usr-sunlan-1","revision":"rev-uD3",
    "permissions":[
      "user.update","user.disable","user.resetPassword","user.delete","user.setDefaultAgent",
      "agent.create","agent.update","agent.delete","profile.create","profile.update","profile.setEnabled","profile.setVisibility","profile.delete","publicKey.revoke"
    ]
  }]}
}
```

**2-10　修改本人密码**。当前密码只用于本次确认，新密码写入 `patch.password`。成功后使用新密码重新登录。

```json
{
  "jsonrpc":"2.0","id":"2-10","method":"Update",
  "params":{"resource":"user","filter":{"username":"hdsunlan"},"revision":"rev-uD3",
    "currentPassword":"<当前密码>","patch":{"password":"<新密码>"}}
}
```

```json
{"jsonrpc":"2.0","id":"2-10","result":{"username":"hdsunlan","userRevision":"usr-sunlan-1","revision":"rev-uD4"}}
```

**2-11　注销本人账号**。从 2-09 另走此分支。本例将同时删除账号、助手和名片，需要 `user.delete`、`agent.delete` 和 `profile.delete`。按[注销清单](目录与权限.md#delete)确认范围后，使用 2-09 的账号版本，显式传 `cascade:true`。若其他页面已修改任一子项，须重查并再次确认。

```json
{
  "jsonrpc":"2.0","id":"2-11","method":"Delete",
  "params":{"resource":"user","filter":{"username":"hdsunlan"},"revision":"rev-uD3",
    "currentPassword":"<当前密码>","cascade":true}
}
```

```json
{"jsonrpc":"2.0","id":"2-11","result":{"username":"hdsunlan","userRevision":"usr-sunlan-1"}}
```

</details>

本人主动冻结用 `Update user` 提交 `patch={"enabled":false}` 和 `params.currentPassword`。解冻由其他管理员办理。改密、冻结和注销一旦提交，原管理 Cookie 与业务会话立即失效。若响应丢失，按[本人账号恢复步骤](绑定与密钥.md#management)核实。

<a id="heartbeat"></a>
<a id="binding"></a>

### 2.3 用户登录、上线和退出

孙岚在 Gateway 输入账号密码。省略 `agents` 就会选中注册时的 `sunlan-work`。管理页可以保持登录。Gateway 独立取得业务令牌，只有首次发布成功后才能接单。不同账号即使复用收件连接，也分别维护会话和密钥。

```mermaid
sequenceDiagram
    participant G as 孙岚的 Gateway
    participant R as 组织中心
    participant N as OPA-relay
    G->>R: 01 登录默认助手 · CreateSession
    R-->>G: 助手名、待激活令牌和会话期限
    G->>G: 生成用户密钥，确认执行端就绪
    G->>N: 02 订阅收件 · GET /opa/v1/relay
    N-->>G: 101 和 OPA-Route
    break 首次发布前放弃上线
        G->>R: 02a 取消本次登录 · CloseSession
        R-->>G: 助手列表为空，原绑定不变
    end
    G->>R: 03 发布路由和公钥 · ReportHeartbeat
    R-->>G: 工作助手上线，版本 1
    loop 每 30 秒
        G->>R: 04 续租 · ReportHeartbeat
        R-->>G: 助手名和新截止时间
    end
    opt 断线且前一次心跳已确认
        G->>N: 05a 重新订阅
        N-->>G: 新连接号
        G->>R: 05b 发布新地址 · ReportHeartbeat
        R-->>G: 原助手，版本 2
    end
    G->>R: 06 停止接单并退出 · CloseSession
    R-->>G: 助手列表为空，已撤址
    G->>N: 07 无其他使用者时关闭 WSS
    N-->>G: WebSocket Close
```

- **上线前**　已有连接可跳过 02。业务令牌只允许在签发后 120 秒内且会话到期前首次发布或取消。若取消，释放无人共用的连接。
- **上线后**　03 成功后才允许查询和接单。04 每 30 秒续租。示例在第一次续租后断线重连，再退出。正常退出无需重连，按下一序号签名即可。心跳和签名退出共用 `seq`，每次成功加一。[重试](绑定与密钥.md#retry)保留原序号，重复响应只处理一次。
- **意外断线**　立即停止收发，无法撤址时租约最迟 90 秒到期。业务查找排除离线卡，管理页显示 `route=null`。上次响应丢失时先按[未决心跳恢复规则](绑定与密钥.md#lease-retry)处理。

<details>
<summary>01　登录默认助手 · 无会话凭据</summary>

**3-01　仅登录默认 Agent**

```json
{
  "jsonrpc": "2.0",
  "id": "3-01",
  "method": "CreateSession",
  "params": {"username":"hdsunlan","password":"<密码>"}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "3-01",
  "result": {
    "purpose": "binding",
    "agents": ["sunlan-work"],
    "accessToken": "<access-B>",
    "sessionExpiresAt": "2026-12-21T14:00:00Z"
  }
}
```

</details>

<details>
<summary>02　收件连接 · WebSocket 握手</summary>

**3-02　订阅收件，响应头返回连接号** · 仅列[握手](../../OPA-relay/docs/README.md#handshake)相关头。

```http
GET /opa/v1/relay HTTP/1.1
Host: relay.bank.example:9001
Upgrade: websocket
Connection: Upgrade
Sec-WebSocket-Version: 13
Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==

HTTP/1.1 101 Switching Protocols
Upgrade: websocket
Connection: Upgrade
Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=
OPA-Route: r-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
```

</details>

<details>
<summary>02a　可选 · 首次发布前取消登录，用 01 的 Bearer</summary>

**3-02a　取消待激活登录，不需要序号和签名**

```json
{"jsonrpc":"2.0","id":"3-02a","method":"CloseSession","params":{}}
```

```json
{"jsonrpc":"2.0","id":"3-02a","result":{"agents":[]}}
```

03 没有回包，只有想继续上线且原连接和执行端仍就绪时才直接重试。否则先发 02a。返回 `INVALID_STATE` 表示已经激活，按[首发恢复规则](绑定与密钥.md#login)签名退出或修复绑定。

</details>

<details>
<summary>03–04　上线和续租 · 使用 01 的令牌</summary>

**3-03　工作助手上线，已启用的信贷秘书开始接单**

```json
{
  "jsonrpc": "2.0",
  "id": "3-03",
  "method": "ReportHeartbeat",
  "params": {
    "seq": 1,
    "route": "r-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "publicKeys": ["MCowBQYDK2VwAyEADB9zI4ekYf9ZviyWCIIKWNMQr0N83qGckXAP1GCj8RY"]
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "3-03",
  "result": {
    "agents": ["sunlan-work"],
    "bindingVersion": 1,
    "expiresAt": "2026-12-21T02:01:30Z",
    "kids": ["kb1"]
  }
}
```

**3-04　工作助手续租一次**

```json
{
  "jsonrpc": "2.0",
  "id": "3-04",
  "method": "ReportHeartbeat",
  "params": {
    "seq": 2,
    "sig": {
      "alg": "EdDSA",
      "kid": "kb1",
      "value": "g-ChoWambNyunDlSBFuGPcCJjwjzjoo2frZ9OQFWs_XgpY4g8VJbm8tdoJlZRv0mN9cnsuT2ZZR0wUS__Y-1Dg"
    }
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "3-04",
  "result": {
    "agents": ["sunlan-work"],
    "bindingVersion": 1,
    "expiresAt": "2026-12-21T02:02:00Z",
    "kids": ["kb1"]
  }
}
```

</details>

<a id="reconnect"></a>

<details>
<summary>05–06　断线重连和退出 · 04 已确认成功</summary>

**3-05　断线重连。05a 重复 02 的握手取得新连接号，05b 用原会话更新地址**

```json
{
  "jsonrpc": "2.0",
  "id": "3-05",
  "method": "ReportHeartbeat",
  "params": {
    "seq": 3,
    "route": "r-cccccccccccccccccccccccccccccccc",
    "sig": {
      "alg": "EdDSA",
      "kid": "kb1",
      "value": "P1ELR1gALBOGjzhOIwdA1DrgHVGz4LuxnLVvdqk_qcK644qWcBvspij1vf2ARTAOJKcjTckmHSTHsaiO8mUcBw"
    }
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "3-05",
  "result": {
    "agents": ["sunlan-work"],
    "bindingVersion": 2,
    "expiresAt": "2026-12-21T02:02:30Z",
    "kids": ["kb1"]
  }
}
```

**3-06　停止接单，签名退出。若跳过 05 则改用序号 3 并重新签名**

```json
{
  "jsonrpc": "2.0",
  "id": "3-06",
  "method": "CloseSession",
  "params": {
    "seq": 4,
    "sig": {
      "alg": "EdDSA",
      "kid": "kb1",
      "value": "jn2ySOeamfOJkkeXCsA_j_OXkg6ke46Ylhkt7qGcW3B5DfaMLsyQyuizrNFo2hPEQpgnzp6n-fkuGo5YFWhBAQ"
    }
  }
}
```

```json
{"jsonrpc":"2.0","id":"3-06","result":{"agents":[]}}
```

</details>

<details>
<summary>07　无其他使用者时关闭 WebSocket</summary>

**3-07　最后一个使用者关闭连接**

| 方向 | WebSocket 控制帧 |
|---|---|
| Gateway → OPA-relay | `Close(code=1000)` |
| OPA-relay → Gateway | `Close(code=1000)`，随后关闭连接 |

</details>

<a id="delivery"></a>
<a id="routing"></a>

### 2.4 找到负责信贷的 Profile、发消息和回信

林悦（`hdlinyue`）的 `linyue-work` 已上线。接 2.3 第 03 步，她要找“负责北京海淀区信贷业务”的秘书。**01 返回的是 Profile。** 选中“孙岚的信贷秘书”后，直接使用卡上的 `agent, route, bindingVersion, keys`，无需另查账号、地址或公钥。

```mermaid
sequenceDiagram
    participant A as 林悦的助手
    participant R as 组织中心
    participant B as 孙岚的助手
    A->>R: 01 按职责找秘书 · Query profile
    R-->>A: 孙岚的信贷秘书和在线绑定
    A->>R: 02 确认本人可收回信 · Query profile
    R-->>A: 林悦的公开名片和当前绑定
    A->>B: 03 指定接待卡 · opa.send
    par 来源
        B->>R: 04a 按林悦的助手名查 · Query agent
        R-->>B: 来源公钥和回程
    and 目标
        B->>R: 04b 按本人接待卡查 · Query profile
        R-->>B: 归属、绑定和可见性
    end
    B->>B: 验签、核权、去重、持久受理
    B-->>A: 05 受理回执 · opa.send 的 result
    par 回执验收 · 本人
        A->>R: 06a 查本人收件绑定 · Query agent
        R-->>A: 当前助手绑定
    and 来源
        A->>R: 06b 查原接待卡 · Query profile
        R-->>A: 来源和验签公钥
    end
    B->>R: 07 答复前复核本人接待卡 · Query profile
    R-->>B: 卡仍公开，当前绑定有效
    B-->>A: 08 业务答复 · opa.event
    par 答复验收 · 本人
        A->>R: 09a 查本人收件绑定 · Query agent
        R-->>A: 当前助手绑定
    and 来源
        A->>R: 09b 查原接待卡 · Query profile
        R-->>A: 来源和验签公钥
    end
    A->>A: 验签并关联原请求，答复只交付一次
```

- **选卡与回程**　林悦选定唯一目标后，02 按自己的助手找一张已启用的公开卡。已知本人公开卡名时可优先按名核验。秘书转问只查本次来源卡。没有回程就停止。
- **收件**　当前绑定、签名、可见性和本地权限必须同时通过。若两帧同时排队且核验条件相同，可[共用一次实时读取](../../OPA-relay/docs/帧与投递.md#inbound)，仍须分别验签。
- **回信**　05 复用 04 的结果，07 在异步答复前复核接待卡。图中 06 和 09 分别对应先后到达的回执和答复。两帧之间可能换机，必须分别核验。答复先到也只交付一次。

| 完整报文 | 操作 |
|---|---|
| [01–02 选卡](examples/收发报文.md#discover) | 林悦按职责查对方卡，再查本人公开回程 |
| [03 发件](examples/收发报文.md#request) · [04 收件核验](examples/收发报文.md#inbound) | 孙岚并行查林悦的助手和自己的接待卡 |
| [05–06 回执](examples/收发报文.md#receipt) | 林悦核对收件绑定、来源名片和原消息号 |
| [07–08 答复](examples/收发报文.md#reply) · [09 验收](examples/收发报文.md#verify) | 孙岚复核接待卡后答复。林悦重新核对两端 |

同一 Gateway 本地直投也执行核验。跨 Gateway 走[中继的三次 POST](../../OPA-relay/docs/README.md#delivery)。`201` 仅表示有订阅者，`202` 表示无订阅者。可信回执或匹配原消息的答复才证明受理。超时且结果不明时[按原任务补读](用例核对.md#sync)。

<a id="recovery"></a>

### 2.5 换机和自动更新密钥

从 2.3 第 04 步后单独开始，不执行重连和退出。孙岚把原来的工作助手迁到新机，无需再注册。她仍然只输入账号密码，Gateway 自动生成、保存和轮换用户密钥。新机激活前，旧机仍可用。图中版本号均指 `bindingVersion`。

```mermaid
sequenceDiagram
    participant A as 林悦的助手
    participant O as 旧 Gateway
    participant R as 组织中心
    participant G as 新 Gateway
    participant N as OPA-relay
    G->>R: 01 只选工作助手<br/>CreateSession
    R-->>G: 新待激活令牌
    G->>G: 生成新钥<br/>检查执行端
    G->>N: 02 订阅新连接<br/>GET /opa/v1/relay
    N-->>G: 101 和新连接号
    G->>R: 03 用新公钥发布<br/>ReportHeartbeat
    R-->>G: 工作助手版本 2，kb2
    O->>R: 04 旧会话续租<br/>ReportHeartbeat
    R-->>O: BINDING_REPLACED，旧机停止收发
    G->>R: 05 自动换钥<br/>ReportHeartbeat
    R-->>G: 工作助手版本 3，kb3
    opt 林悦下次发件时缓存已过期
        A->>R: 06 按原卡名刷新 · Query profile
        R-->>A: 原卡名、新路由和 kb3
    end
```

<details>
<summary>01–03　新机重新验密，获取连接号后发布</summary>

**5-01　新机只选择工作助手**

```json
{
  "jsonrpc": "2.0",
  "id": "5-01",
  "method": "CreateSession",
  "params": {"username":"hdsunlan","password":"<密码>"}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "5-01",
  "result": {
    "purpose": "binding",
    "agents": ["sunlan-work"],
    "accessToken": "<access-C>",
    "sessionExpiresAt": "2026-12-21T14:00:00Z"
  }
}
```

**5-02　按 2.3 建立新的收件连接，握手随机数每次重新生成**

```http
GET /opa/v1/relay HTTP/1.1
Host: relay.bank.example:9001
Upgrade: websocket
Connection: Upgrade
Sec-WebSocket-Version: 13
Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==

HTTP/1.1 101 Switching Protocols
Upgrade: websocket
Connection: Upgrade
Sec-WebSocket-Accept: BACScCJPNqyz+UBoqMH89VmURoA=
OPA-Route: r-cccccccccccccccccccccccccccccccc
```

**5-03　首次发布使用新 `Bearer <access-C>`**

```json
{
  "jsonrpc": "2.0",
  "id": "5-03",
  "method": "ReportHeartbeat",
  "params": {
    "seq": 1,
    "route": "r-cccccccccccccccccccccccccccccccc",
    "publicKeys": ["MCowBQYDK2VwAyEAaDWtFQcvVNR_wS_5T-u-M46H3fIhra-DJLryT7FH3Eo"]
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "5-03",
  "result": {
    "agents": ["sunlan-work"],
    "bindingVersion": 2,
    "expiresAt": "2026-12-21T02:02:30Z",
    "kids": ["kb2"]
  }
}
```

</details>

<details>
<summary>04–06　旧机会话失效，新机自动换钥，原卡同步变化</summary>

**5-04　旧机使用原 `Bearer <access-B>` 和 kb1，不能覆盖工作助手**

```json
{
  "jsonrpc": "2.0",
  "id": "5-04",
  "method": "ReportHeartbeat",
  "params": {
    "seq": 3,
    "sig": {
      "alg": "EdDSA",
      "kid": "kb1",
      "value": "VhxSeJK4y5F1qPHe91qcBYx1Z9LcoH1jOyf6142xV7HIlEGXWq6qCYQFxs8OnM6w4KjjRp3wCWV9DEKa8-i3Dw"
    }
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "5-04",
  "error": {
    "code": -32010,
    "message": "原会话已无可续租的 Agent",
    "data": {"errorCode":"BINDING_REPLACED"}
  }
}
```

**5-05　新机使用 `Bearer <access-C>` 和 kb2 签名，提交完整目标公钥组**

```json
{
  "jsonrpc": "2.0",
  "id": "5-05",
  "method": "ReportHeartbeat",
  "params": {
    "seq": 2,
    "publicKeys": ["MCowBQYDK2VwAyEA2if2eOqCPYXvWckwgbp4S5zVVpXmws_IZ-ScX-L10qo"],
    "sig": {
      "alg": "EdDSA",
      "kid": "kb2",
      "value": "pzBq5ZvhODZhBRWARv4jtgWz_sciUlhYj0Rsy-hWjHX0_2ZDSpCGaKIb9YbZoeh_I-1Qr0vuZLXDf7fdZS5QDQ"
    }
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "5-05",
  "result": {
    "agents": ["sunlan-work"],
    "bindingVersion": 3,
    "expiresAt": "2026-12-21T02:03:00Z",
    "kids": ["kb3"]
  }
}
```

**5-06　林悦使用自己的业务令牌按原卡名刷新**

```json
{
  "jsonrpc": "2.0",
  "id": "5-06",
  "method": "Query",
  "params": {"resource":"profile","filter":{"name":"孙岚的信贷秘书"}}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "5-06",
  "result": {
    "items": [
      {
        "name": "孙岚的信贷秘书",
        "displayName": "信贷咨询",
        "description": "负责北京海淀区信贷业务",
        "skills": [],
        "username": "hdsunlan",
        "agent": "sunlan-work",
        "route": "r-cccccccccccccccccccccccccccccccc",
        "bindingVersion": 3,
        "expiresAt": "2026-12-21T02:03:00Z",
        "keys": [
          {
            "kid": "kb3",
            "publicKey": "MCowBQYDK2VwAyEA2if2eOqCPYXvWckwgbp4S5zVVpXmws_IZ-ScX-L10qo"
          }
        ]
      }
    ]
  }
}
```

</details>

03 成功后，旧机不再处理该助手的任何消息。04 返回 [BINDING_REPLACED](examples/rpc.md#checks)，旧端停止收发，不自动抢回绑定。05 成功后销毁已移除的私钥。06 仅在需要刷新目标时执行。原卡已隐藏、停用或离线就停止投递。[断线、撤钥和历史验签](绑定与密钥.md#recovery)

<a id="formats"></a>

## 3. 数据接口

下表按对象列出逻辑存储字段，以及每个 `Query.result.items[]` 能看到的字段。账号、助手和名片各自存一份静态资料。在线地址和公钥从当前绑定关联读取。

- **本人 / 管理员**　管理页中，本人读自己的全部记录，管理员读本组织全部记录。本人用已激活的业务 Bearer 也可读自己的管理字段，但只能查到在线助手和已启用的在线卡。
- **其他用户**　只查启用账号下公开、启用且在线的卡，以及至少有一张此类卡的助手。管理员使用业务 Bearer 跨账号时也按此列返回。不可见或无匹配统一返回 `{"items":[]}`。
- **版本**　`userRevision` 是开户代次，独立建 Agent 时确认所属账号。`revision` 是当前静态目录版本，改删时只回传它。`bindingVersion` 只管在线投递。三者都由中心维护。

### 3.1 User · 账号

| 字段 | 存储内容 | 本人 / 管理员查询 | 其他用户查询 |
|---|---|---|---|
| `username` | 组织内唯一的小写账号，注销后可重用 | 返回 | 无记录 |
| `userRevision` | 本次开户的固定代次，同名重开换新 | 返回 | 无记录 |
| `password` | 只写输入。中心在 `users.password` 中保存 Argon2id 摘要（含盐和参数），不保存原文 | 永不返回 | 无记录 |
| `displayName` | 人的展示名，缺省或空串使用账号名 | 返回 | 无记录 |
| `role` | `user` 或 `admin` | 返回 | 无记录 |
| `enabled` | 账号开关，默认真。冻结即撤销全部会话 | 返回 | 无记录 |
| `defaultAgent` | 默认助手名。没有助手时为 `null` | 返回，可为 `null` | 无记录 |
| `permissions` | 普通用户的本人写权限，开户时取默认列表或管理员显式授权 | 返回完整列表 | 无记录 |
| `revision` | 包含本账号及下级资料变更的不透明版本 | 返回 | 无记录 |

账号查询只返回除 `password` 外的八个字段。可按人名匹配他人公开名片，但不能据此读取对方的 User 对象。企业账号查询样例见 [E6-05](企业场景.md#standalone) 和 [E9-01](企业场景.md#visibility)。

### 3.2 Agent · 助手

| 字段 | 存储或关联来源 | 本人 / 管理员查询 | 其他用户查询 |
|---|---|---|---|
| `name` | 本层存储，组织内唯一，删除后保留占用 | 返回 | 返回 |
| `username` | 父账号名 | 返回 | 返回 |
| `userRevision` | 中心内部核对父账号代次，独立建助手时由调用方提供 | 省略 | 省略 |
| `description` | 助手说明，缺省或空串使用助手名 | 返回 | 返回 |
| `revision` | 助手及其名片的静态资料版本 | 返回 | 省略 |
| `route` | 运行时关联当前租约，值为 Nchan 连接号 | 在线返回地址，离线为 `null` | 在线地址 |
| `bindingVersion, expiresAt` | 当前绑定版本和租约截止时间 | 在线返回 | 返回 |
| `keys[]` | 当前用户公钥，`kid` 和 `publicKey` 各自唯一 | 在线返回 | 返回 |

助手静态记录保存 `name, username, description, revision`。开户代次从父账号读取，查助手不返回该字段。续租只更新租约，同一助手的名片共享绑定。对照 [4-04a 他人视图](examples/收发报文.md#inbound)和 [4-06a 本人视图](examples/收发报文.md#receipt)。

### 3.3 Profile · 秘书名片

| 字段 | 存储或关联来源 | 本人 / 管理员查询 | 其他用户查询 |
|---|---|---|---|
| `name` | 本层存储的稳定卡名，组织内唯一，删除后保留占用 | 返回 | 返回 |
| `agent` | 父助手名 | 返回 | 返回 |
| `displayName` | 名片标题，缺省或空串使用卡名，拒绝纯空白 | 返回 | 返回 |
| `description` | 职责，默认空串 | 返回 | 返回 |
| `skills[]` | [技能清单](字段对照.md#card)，默认空数组 | 返回 | 返回 |
| `enabled` | 随开户创建的卡自动启用，单独创建的卡初始停用 | 返回 | 省略 |
| `visible` | 是否对外公开，开户首卡默认公开，独立建卡默认私有 | 返回 | 省略 |
| `semanticOptIn` | 建卡时有职责或技能默认开启，两者都清空时关闭 | 返回 | 省略 |
| `availability` | 在岗提示 `available / away`，传 `null` 清除 | 已设置才返回 | 省略 |
| `unreachableHint` | 联系提示，非空白字符串，传 `null` 清除 | 已设置才返回 | 省略 |
| `revision` | 单卡静态资料版本 | 返回 | 省略 |
| `username` | 从父助手关联取得 | 返回 | 返回 |
| `route` | 从助手绑定读取，停用卡也按无地址处理 | 可投递时返回地址，否则 `null` | 在线地址 |
| `bindingVersion, expiresAt, keys[]` | 关联同一份有效绑定 | 有地址时返回 | 返回 |

名片只保存前十一项。`agent` 指向父助手，`username` 及以下字段不在卡上重复写入。`visible=false` 时本人仍可在账号内使用此卡，但不能用它提供跨账号回程。`enabled=false` 停止该卡接单，`availability` 只作提示。对照 [4-01 公开名片](examples/收发报文.md#discover)、[4-04b 本人视图](examples/收发报文.md#inbound)与[离线名片](搜索与名片.md#management)。

<a id="api"></a>

## 4. 接口速查

| 方法 | 请求 `params` | 成功 `result` |
|---|---|---|
| [`CreateSession`](绑定与密钥.md#login) | `username, password`。默认业务登录，可选 `agents` 指定本人唯一助手。管理登录传 `purpose=management` | `purpose`。业务另有 `agents, accessToken, sessionExpiresAt`，管理登录设置 Cookie |
| [`Create`](目录与权限.md#write) | 传 `resource, data`。`user` 共用一个开户接口。[自助注册](目录与权限.md#register)须内嵌首个助手和首卡，管理员可只建账号 | 账号返回 `username, userRevision, revision`，助手和名片返回 `name, revision` |
| [`Query`](搜索与名片.md#queries) | 目录传 `resource`，可选 `filter, limit, cursor`。仅 `profile` 用 `text`。历史公钥只按 `filter.agent, filter.kid` 查 | `items` 数组，有下一页才返回 `nextCursor` |
| [`Update`](目录与权限.md#revision) | `resource, filter, revision, patch`。本人改密或冻结另传 `currentPassword`。撤钥用 `resource=publicKey`、`filter.username, filter.kid` 和 `patch.status=revoked`，省略 `revision` | 目录同 `Create`。撤钥返回 `username, kid, status` |
| [`Delete`](目录与权限.md#delete) | `resource, filter, revision`。本人注销另传 `currentPassword`。删除账号或助手可按权限指定 `cascade:true` | 账号返回 `username, userRevision`，其他返回 `name` |
| [`ReportHeartbeat`](绑定与密钥.md#heartbeat) | 首次 `seq=1, route, publicKeys`。后续 `seq, sig`，重连加 `route`，换钥加 `publicKeys` | `agents, bindingVersion, expiresAt, kids` |
| [`CloseSession`](绑定与密钥.md#login) | 管理退出或取消待激活登录传 `{}`。已激活传 `seq, sig`，可选 `agents` 指定当前助手 | 管理返回 `closed=true`，业务退出或取消返回 `agents=[]` |

**请求校验**　[OpenAPI](openapi.yaml) 的 `x-opa-rpc-methods` 按方法列出参数和凭据。无凭据的 `Create` 仅限 `user`，按 `Create.anonymousParams` 校验完整 `params`。管理会话按 `Create.params` 校验。`Update` 按[补丁字段](目录与权限.md#grants)逐项核权。

**响应校验**　先用 `id` 关联原请求。按 [OpenAPI](openapi.yaml) 的 `x-opa-rpc-methods` 选择方法。请求带 `params.resource` 时，按 `resultByResource[params.resource]` 校验结果，其余按 `result` 校验。不能只验通用响应结构或按名称猜资源。业务错误要核对[错误码组合](examples/rpc.md#codes)。见[离线检查](用例核对.md#contracts)。

### 4.1 该用哪种凭据

**创建账号统一用 `Create user`。** 两种调用都传 `method="Create"`、`params.resource="user"` 和 `params.data`，成功返回账号、开户代次和版本，不签发会话。服务端按凭据选择[校验规则](目录与权限.md#register)，客户端无需传模式。

- [自助注册](#manage)不带凭据。开放模式默认允许，监管模式默认禁止。`data` 必填 `username, password, agent.name, agent.profile.name`，不能指定权限。
- [管理员开户](企业场景.md#manage)带管理员 Cookie，检查 `user.create`。`data` 必填 `username, password`，内嵌助手、首卡或指定授权时另查对应权限。两种预设均允许。
- 普通用户 Cookie 和业务 Bearer 都不能开户。无效凭据或同时携带 Cookie 与 Bearer 返回 `UNAUTHENTICATED`，不回退到匿名注册。`CreateSession` 只按账号密码认证，忽略浏览器附带的旧 Cookie，拒绝 Bearer。

[管理会话失效与恢复](绑定与密钥.md#management)

| 凭据 | 读取范围 | 允许的操作 |
|---|---|---|
| 无凭据 | 不可查 | 账号密码登录，或按 `selfRegistration` 自助注册 |
| 管理员 Cookie | 全组织目录 | 按 `adminPermissions` 写目录和撤钥，可退出管理会话 |
| 普通用户 Cookie | 本人全部目录，其他人的公开在线项 | 按 [`permissions`](目录与权限.md#permissions) 管理本人账号、助手、名片和公钥，或退出管理会话 |
| 待激活 Bearer | 不可查 | 首次心跳或取消本次登录 |
| 已激活 Bearer | 本人账号、本人在线助手及其已启用名片、其他人的公开在线项 | 心跳、签名退出。管理员也遵守此范围 |

普通用户的默认权限见[权限对照表](目录与权限.md#comparison)。持 `user.setPermissions` 的管理员可用 `Update user` 整组替换目标用户的写权限。登录、查询、心跳和退出按凭据、归属和可见性检查。

### 4.2 怎样选查询条件

`filter` 对标识符精确匹配，对文本做关键词匹配。只有 Profile 接受 `text`，两者同时使用时先过滤再按语义排序。

| 想找什么 | `Query.params` |
|---|---|
| 已知卡名，精确查 | `{"resource":"profile","filter":{"name":"孙岚的信贷秘书"}}` |
| 资料里有“信贷” | `{"resource":"profile","filter":{"keyword":"信贷"}}` |
| 孙岚名下能办理海淀区贷款的秘书 | `{"resource":"profile","filter":{"username":"hdsunlan"},"text":"谁能办理海淀区贷款"}` |

查询 Profile 时 `text=""` 或全空白等同省略。`limit` 默认 5、最大 100。续页保留原条件和页大小，将 `nextCursor` 原样填入 `cursor`。无结果返回 `{"items":[]}`。给模型的 `opa_find` 结果只含名片资料。见[中心分页](搜索与名片.md#page)和[工具筛选与返回字段](搜索与名片.md#gateway)。

<a id="write-target"></a>

### 4.3 怎样定位写入目标

| 目录对象 | 新建时指定的归属 | 改删时唯一允许的 `filter` |
|---|---|---|
| `user` | `Create user` 使用 `data.username`，适用于自助注册和管理员开户 | `{"username":"hdsunlan"}` |
| `agent` | `data.username, data.userRevision` | `{"name":"sunlan-work"}` |
| `profile` | `data.agent` | `{"name":"孙岚的信贷秘书"}` |

独立新建助手或名片分别需要 `agent.create` 或 `profile.create`。建卡时指定 `visible` 另需 `profile.setVisibility`。开户内嵌对象由父对象确定归属。改删时 `params.revision` 只填目标本身的版本。已知版本无需先查。[可写字段](目录与权限.md#write) · [清空资料](目录与权限.md#clear) · [版本变化](目录与权限.md#revision)

**公钥记录**　`publicKey` 只支持查验和撤销。实时验签直接用 `keys`。[历史查验](搜索与名片.md#history)按助手查授权区间，[本人或管理员撤销](绑定与密钥.md#recovery)按用户撤销公钥。

<a id="retry-guide"></a>

### 4.4 没收到响应怎么办

| 操作 | 处理方式 |
|---|---|
| [个人注册](目录与权限.md#register) | 用原账号密码管理登录，核对本人助手和名片，不能仅凭请求 `id` 或重名判断成功 |
| [管理会话新建目录项](目录与权限.md#create-retry) | 在同一管理会话用原 `id`、原 `params` 重试。换会话先核对目录 |
| [更新或删除](目录与权限.md#revision) | 会话仍有效且有权时，按原键查询并核对代次、状态。禁止拿新版本自动重放旧写入 |
| [本人改密、冻结或注销](绑定与密钥.md#management) | 成功后原会话立即失效。改密后用新密码登录核实。冻结或注销自己时，由另一位有效管理员按原账号及代次核实。旧 Cookie 失效本身不能证明操作成功 |
| [首次发布](绑定与密钥.md#login) | 仍想上线且连接、执行端都就绪才重试。否则先用空参数取消 |
| [后续心跳](绑定与密钥.md#lease-retry) | 可重试时原样重发，仅换 RPC `id`。若原请求含已失效地址，禁止重发，确认由本机接管后重新登录 |
| [签名退出](绑定与密钥.md#retry) | 用原会话、原 `seq`、原参数和签名，换 RPC `id`。不附加新地址，不确认成功就不报告已撤址 |
| [发消息](用例核对.md#sync) | 确认未投递才重投工作请求。投递结果未知先补读，不能以中继状态判定受理 |

[联调报文与错误码](examples/rpc.md) · [跨组件用例核对](用例核对.md) · [离线契约检查](check_contracts.py)

Gateway 接入请使用[本版 OpenAPI](openapi.yaml)和[单助手绑定示例](../../OPA-relay/client/center_binding.py)。版本差异见[字段对照](字段对照.md)。
