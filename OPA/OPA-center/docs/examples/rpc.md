# 联调补充样例

[个人场景报文](../README.md#opa) · [企业场景报文](../企业场景.md) · [字段约束](../openapi.yaml) · [控制签名](../绑定与密钥.md#control-signature)

<a id="keys"></a>

## 1. 测试公钥与请求头

示例为离线核对准备，时间、连接号、口令和令牌均为示例值。真实联调替换为本次会话数据并重新签名。下表使用 Ed25519 SPKI DER 的无填充 base64url。

| 账号 | kid | publicKey |
|---|---|---|
| hdlinyue | ka1 | `MCowBQYDK2VwAyEANMgcn-YG3f0i6ZLy5wb8YjY_3YYKgG9IZCp91R-lh_c` |
| hdsunlan | kb1 | `MCowBQYDK2VwAyEADB9zI4ekYf9ZviyWCIIKWNMQr0N83qGckXAP1GCj8RY` |
| hdsunlan | kb2 | `MCowBQYDK2VwAyEAaDWtFQcvVNR_wS_5T-u-M46H3fIhra-DJLryT7FH3Eo` |
| hdsunlan | kb3 | `MCowBQYDK2VwAyEA2if2eOqCPYXvWckwgbp4S5zVVpXmws_IZ-ScX-L10qo` |

```http
POST /opa/v1/center HTTP/1.1
Host: center.bank.example
Content-Type: application/json
Authorization: Bearer <access-B>
```

示例签名中 `tokenHash` 的输入是包括尖括号在内的令牌原文，如 `<access-B>` 或 `<access-C>`。组织中心 RPC 响应设置 `Cache-Control: no-store`。上面的 Bearer 用于业务调用。`Create user` 自助注册不带凭据，管理员开户带管理 Cookie，均不签发会话。`CreateSession` 使用账号密码，浏览器随请求自动提交的旧 Cookie 不参与登录认证。管理登录成功后替换旧 Cookie，后续管理调用只带 Cookie。

```http
Set-Cookie: opa_session=<会话>; Path=/opa/v1/center; Secure; HttpOnly; SameSite=Strict
```

<a id="binding"></a>

## 2. 重连和退出

**重连。** [3-05 完整请求和响应](../README.md#reconnect)从首次续租成功后开始。重新订阅后用 `seq=3` 和新地址发布。若上次心跳未确认，先按[断线恢复规则](../绑定与密钥.md#lease-retry)选择序号和密钥。

**退出管理页。** 本例携带管理 Cookie，成功后清除此 Cookie，不改变在线助手。同样的空参数配待激活 Bearer 可[取消登录](../README.md#binding)。已激活的 Bearer 必须签名退出。

```json
{"jsonrpc":"2.0","id":"b2","method":"CloseSession","params":{}}
```

```json
{"jsonrpc":"2.0","id":"b2","result":{"closed":true}}
```

<a id="resolve"></a>

## 3. 查询与回程

[按职责找 Profile、收件反查和回信](../README.md#routing) · [纯过滤、离线对象和历史密钥](../搜索与名片.md)

**混合查询。** 本例沿用[个人场景 2.4](../README.md#routing) 的原地址，未执行 3-05 重连。林悦先用 `filter.username` 确定孙岚的账号，再用 `text` 对名片按语义排序。命中对象是 Profile。另见[纯关键词和两页报文](../搜索与名片.md#page)。

```json
{
  "jsonrpc": "2.0",
  "id": "q1",
  "method": "Query",
  "params": {"resource":"profile","text":"谁能办理海淀区贷款","filter":{"username":"hdsunlan"}}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "q1",
  "result": {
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
        "keys": [
          {
            "kid": "kb1",
            "publicKey": "MCowBQYDK2VwAyEADB9zI4ekYf9ZviyWCIIKWNMQr0N83qGckXAP1GCj8RY"
          }
        ]
      }
    ]
  }
}
```

<a id="checks"></a>

## 4. 失败时怎样处理

有效请求的业务错误随 HTTP 200 返回。按 `error.data.errorCode` 处理，不依赖可读的 `message` 文案。下列失败分支相互独立。没有收到响应时参见[超时处理表](../README.md#retry-guide)。

<a id="registration"></a>

### 4.1 自助注册与管理员开户

| 操作 | 携带的凭据 | 响应丢失时 |
|---|---|---|
| [自助注册 `Create user`](../README.md#manage) | 无 | 用原账号和密码管理登录，按本人账号查询并核对默认助手和首卡。不能确认就停止。`id` 只关联响应，不自动重发或补建 |
| [管理员开户 `Create user`](../企业场景.md#manage) | 管理员 Cookie | 在同一管理会话用原 `id`、原 `params` 重试。换会话先查原键核实，见[新建重试](../目录与权限.md#create-retry) |

**r1　关闭自助注册。** [监管模式](../目录与权限.md#comparison)默认关闭 `selfRegistration`。以下请求合法且不带凭据，仍返回 `FORBIDDEN`。若[覆盖配置](../目录与权限.md#config)开启自助注册，三个名称可用时同一请求即可成功。

```json
{
  "jsonrpc": "2.0",
  "id": "r1",
  "method": "Create",
  "params": {
    "resource": "user",
    "data": {
      "username": "hdwangchen",
      "password": "<密码>",
      "agent": {
        "name": "wangchen-work",
        "profile": {
          "name": "王辰的工作秘书"
        }
      }
    }
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "r1",
  "error": {"code":-32003,"message":"未开启自助注册","data":{"errorCode":"FORBIDDEN"}}
}
```

**同一请求，只换凭据。** 每次测试都从三个名称未占用的状态开始，保持 r1 的 `method` 和 `params` 不变。表中使用未覆盖的预设。

| r1 携带的凭据 | 开放模式 | 监管模式 |
|---|---|---|
| 无 | 自助注册成功 | `FORBIDDEN` |
| 管理员 Cookie | 管理员开户成功 | 管理员开户成功 |
| 普通用户 Cookie 或有效业务 Bearer | `FORBIDDEN` | `FORBIDDEN` |
| 失效凭据，或 Cookie 和 Bearer 同时出现 | `UNAUTHENTICATED` | `UNAUTHENTICATED` |

管理员创建 r1 的完整目录需要 `user.create`、`agent.create`、`profile.create`、`profile.setEnabled` 和 `profile.setVisibility`。两种成功路径都只返回 `username, userRevision, revision`，不签发会话。

**开放模式下再检查三个边界。**

| 操作 | 结果 |
|---|---|
| 无凭据时在 `params.data` 加 `permissions`（含 `[]`），或删去 `params.data.agent.profile` | `INVALID_PARAMS`，不创建任何对象 |
| 匿名注册成功后原样重发，或改用已占用的助手名或卡名 | `ALREADY_EXISTS`，不返回原注册结果 |
| 注册后持本人管理 Cookie [再建第二个 Agent](../README.md#manage) | `FORBIDDEN`。已有 1 个 Agent，仍可[增加名片](../README.md#self-service) |

### 4.2 目录、绑定与查询

**r2　林悦使用本人的管理 Cookie 修改孙岚的名片。** 即使给出 [2-04](../README.md#manage) 返回的正确版本，中心也按归属拒绝整次修改。

```json
{"jsonrpc":"2.0","id":"r2","method":"Update","params":{"resource":"profile","filter":{"name":"孙岚的信贷秘书"},"revision":"rev-pC8","patch":{"visible":false}}}
```

```json
{"jsonrpc":"2.0","id":"r2","error":{"code":-32003,"message":"只能编辑本人的名片","data":{"errorCode":"FORBIDDEN"}}}
```

<details>
<summary>越权建卡、旧修订覆盖和换机后旧端续租</summary>

**e1　监管模式下，孙岚在[获授权](../企业场景.md#visibility)前用本人管理 Cookie 新建卡**

```json
{
  "jsonrpc": "2.0",
  "id": "e1",
  "method": "Create",
  "params": {
    "resource": "profile",
    "data": {"agent":"sunlan-work","name":"孙岚的风险分析秘书"}
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "e1",
  "error": {"code":-32003,"message":"未获建卡权限","data":{"errorCode":"FORBIDDEN"}}
}
```

**e2　孙岚用本人的管理 Cookie 和过期版本更新已修改的名片**

```json
{
  "jsonrpc": "2.0",
  "id": "e2",
  "method": "Update",
  "params": {
    "resource": "profile",
    "filter": {"name":"孙岚的信贷秘书"},
    "revision": "rev-pOld",
    "patch": {"description":"新职责"}
  }
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "e2",
  "error": {"code":-32009,"message":"资料已变化","data":{"errorCode":"REVISION_CONFLICT"}}
}
```

**e3　旧机续租。** [5-04 原会话被接管](../README.md#recovery)展示完整请求和 `BINDING_REPLACED` 响应。

</details>

<details>
<summary>e4　向量模型不可用 · e5　翻页游标失效</summary>

```json
{
  "jsonrpc": "2.0",
  "id": "e4",
  "method": "Query",
  "params": {"resource":"profile","text":"谁能办理海淀区贷款"}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "e4",
  "error": {"code":-32013,"message":"语义检索暂不可用","data":{"errorCode":"SEMANTIC_UNAVAILABLE"}}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "e5",
  "method": "Query",
  "params": {"resource":"profile","filter":{"keyword":"信贷"},"limit":1,"cursor":"<过期游标>"}
}
```

```json
{
  "jsonrpc": "2.0",
  "id": "e5",
  "error": {"code":-32012,"message":"游标已失效","data":{"errorCode":"INVALID_CURSOR"}}
}
```

</details>

<a id="codes"></a>

### 4.3 错误码与恢复

先按原请求确认操作。管理会话 `Create` 的幂等键、心跳和退出共用的序号、注册和其他写操作的恢复方式见[超时处理表](../README.md#retry-guide)。错误码组合不符合 [Error](../openapi.yaml) 时保留未决状态，不凭错误文案自动重放。

| `code` | `errorCode` | 处理 |
|---|---|---|
| -32602 | `INVALID_PARAMS` | 检查注册必填项、未知字段、纯空白值、空补丁及资料合并后的语义开关 |
| -32001 | `UNAUTHENTICATED` | 停用失效凭据，按[管理会话恢复](../绑定与密钥.md#management)或业务登录流程重新认证。先核实未决写操作 |
| -32003 | `FORBIDDEN` | 检查自助注册开关、操作权限、资源归属、账号是否已有助手和本人密码确认，不自动重试。普通查询对不可见项返回 `{"items":[]}` |
| -32004 | `NO_DEFAULT` | 账号没有默认助手。持有 `agent.create` 的管理员或本人可添加首个助手 |
| -32004 | `NOT_FOUND` | 写入目标不存在，核对原标识，禁止改选其他对象 |
| -32009 | `REVISION_CONFLICT` | 重读并确认目标和改动范围，同名重开后终止原操作 |
| -32009 | `ALREADY_EXISTS` | 核对名称，不能据此认定注册成功。助手名与卡名删除后不能复用 |
| -32009 | `HAS_CHILDREN` | 按权限先删子项，或在确认范围后按[级联规则](../目录与权限.md#delete)显式删除 |
| -32009 | `INVALID_STATE` | 检查是否在保护最后一名管理员，或用了不符合当前会话状态的操作。见[首发和取消顺序](../绑定与密钥.md#login) |
| -32010 | `IDEMPOTENCY_CONFLICT` | 核对原操作。带管理 Cookie 的 `Create` 按管理会话和 `id` 识别重试，心跳及签名退出按业务会话和 `seq` 识别 |
| -32010 | `BINDING_REPLACED` | 停止使用被接管的旧绑定，不自动重新抢占 |
| -32010 | `LEASE_EXPIRED` | 本次未提交。原会话有效时沿用该 `seq`，补上当前 `route`，用切换前的钥[重新签名](../绑定与密钥.md#lease-retry) |
| -32010 | `INVALID_SEQUENCE` | 核对最近一次提交和当前未决操作，禁止跳号 |
| -32012 | `INVALID_CURSOR` | 丢弃旧游标和已合并的旧页，按当前权限和条件重查第一页 |
| -32603 | `INTERNAL_ERROR` | 服务端内部异常。先核对目标是否已写入，按原操作的重试规则恢复，持续失败时联系运维 |
| -32013 | `SEMANTIC_UNAVAILABLE` | 模型或当前文本计算不可用，稍后重试。若只需关键词，明确改用 `filter` |
