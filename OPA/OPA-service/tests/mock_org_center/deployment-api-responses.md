# 组织中心样例部署接口响应记录

实测时间为 2026-12-07 15:41:47 UTC+08:00。通过 HTTPS 直连 `https://ioalab.openjiuwen.com`，使用部署方提供的私有 CA 验证证书及域名，禁用代理和重定向跟随。

9 个接口的匿名检查全部通过。以下记录本次实际收到的 JSON 响应，涵盖公开查询、无效登录参数和缺少鉴权的请求。文末另录真实测试账号的管理登录和绑定登录响应。
这些是[旧版 REST/ARD 接口](openapi.yaml)的历史记录。当前官方站点使用 [Center JSON-RPC](../../../docs/OPA-center/openapi.yaml)。

| 接口 | 实际状态码 | 返回结果 |
| --- | --- | --- |
| `GET /ard/v1/agents` | 200 | `items（0 项）` |
| `POST /ard/v1/search` | 200 | `results（0 项）` |
| `POST /opa/v1/sessions` | 400 | `INVALID_ARGUMENT` |
| `POST /opa/v1/members` | 401 | `UNAUTHENTICATED` |
| `GET /opa/v1/me/card` | 401 | `UNAUTHENTICATED` |
| `PATCH /opa/v1/me/card` | 401 | `UNAUTHENTICATED` |
| `POST /opa/v1/me/bindings` | 401 | `UNAUTHENTICATED` |
| `PUT /opa/v1/leases/{username}/{bindingVersion}` | 401 | `UNAUTHENTICATED` |
| `DELETE /opa/v1/leases/{username}/{bindingVersion}` | 401 | `UNAUTHENTICATED` |

## `GET /ard/v1/agents`

实际请求路径为 `/ard/v1/agents`。

查询参数

```json
{
  "filter": "displayName = 'api-smoke-1590c008643d12a0'"
}
```


返回 `HTTP 200`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "items": []
}
```


## `POST /ard/v1/search`

实际请求路径为 `/ard/v1/search`。

请求体

```json
{
  "query": {
    "text": "api-smoke-1590c008643d12a0"
  }
}
```


返回 `HTTP 200`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "results": []
}
```


## `POST /opa/v1/sessions`

实际请求路径为 `/opa/v1/sessions`。

请求体

```json
{
  "username": "api-smoke-1590c008643d12a0",
  "password": ""
}
```


返回 `HTTP 400`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "errorCode": "INVALID_ARGUMENT",
  "message": "密码不能为空。"
}
```


## `POST /opa/v1/members`

实际请求路径为 `/opa/v1/members`。

请求体

```json
{
  "agentCard": {
    "name": "api-smoke-1590c008643d12a0"
  },
  "initialPassword": "<已省略的随机测试密码>"
}
```


返回 `HTTP 401`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "errorCode": "UNAUTHENTICATED",
  "message": "凭据无效。"
}
```


## `GET /opa/v1/me/card`

实际请求路径为 `/opa/v1/me/card`。

返回 `HTTP 401`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "errorCode": "UNAUTHENTICATED",
  "message": "凭据无效。"
}
```


## `PATCH /opa/v1/me/card`

实际请求路径为 `/opa/v1/me/card`。

请求体

```json
{
  "revision": "probe",
  "description": "api-smoke-1590c008643d12a0"
}
```


返回 `HTTP 401`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "errorCode": "UNAUTHENTICATED",
  "message": "凭据无效。"
}
```


## `POST /opa/v1/me/bindings`

实际请求路径为 `/opa/v1/me/bindings`。

请求头 `Idempotency-Key: api-smoke-1590c008643d12a0`。

请求体

```json
{
  "supportedInterfaces": [
    {
      "url": "https://gateway.example.invalid/a2a",
      "protocolBinding": "JSONRPC",
      "protocolVersion": "1.0"
    }
  ],
  "messagePublicKey": "MCowBQYDK2VwAyEAm09ffd1RWvw7SYSNyWIyEXNMxlcsyVHM44EDRwygKms"
}
```


返回 `HTTP 401`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "errorCode": "UNAUTHENTICATED",
  "message": "凭据无效。"
}
```


## `PUT /opa/v1/leases/{username}/{bindingVersion}`

实际请求路径为 `/opa/v1/leases/api-smoke-1590c008643d12a0/1`。

请求体

```json
{
  "seq": 2
}
```


返回 `HTTP 401`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "errorCode": "UNAUTHENTICATED",
  "message": "凭据无效。"
}
```


## `DELETE /opa/v1/leases/{username}/{bindingVersion}`

实际请求路径为 `/opa/v1/leases/api-smoke-1590c008643d12a0/1`。

返回 `HTTP 401`，`Content-Type: application/json`。
响应头还包含 `Cache-Control: no-store`。

```json
{
  "errorCode": "UNAUTHENTICATED",
  "message": "凭据无效。"
}
```


## `POST /opa/v1/sessions` 测试账号登录补测

管理员经 HTTPS 创建测试账号 `api-smoke-f0bb0be06762c6e2`，开户返回 `HTTP 201`。下面两次登录均显式填写该账号和同一非空测试密码。请求示例中的密码、响应中的 Cookie 值和访问令牌已省略。

| 请求 JSON 字段 | 管理会话 | 绑定会话 |
| --- | --- | --- |
| `username` | `api-smoke-f0bb0be06762c6e2` | `api-smoke-f0bb0be06762c6e2` |
| `password` | 〈测试密码〉 | 〈测试密码〉 |
| `purpose` | `management` | `binding` |

管理会话返回 `HTTP 204`，响应体为空。响应包含 `Set-Cookie: opa_session=<已省略>; Path=/; Secure; HttpOnly; SameSite=Lax`。

绑定会话返回 `HTTP 200`，响应体为 `{"accessToken":"<已省略>"}`。


## Alice 名片与 Agent 发布实测

通过私有 CA 校验并直连样例部署。下表记录发布当次的结果。下方的完整名片、目录及搜索响应体来自随后的一次复查。复查仅重新登录并读取，未重复提交 PATCH 或发布绑定。

| 请求 | 当次状态码 | 返回值 |
| --- | --- | --- |
| `POST /opa/v1/sessions`，`purpose=management` | 204 | 响应体为空，设置 `opa_session` Cookie |
| `GET /opa/v1/me/card` | 200 | 返回 Alice 的名片 |
| `PATCH /opa/v1/me/card` | 200 | 返回保存后的名片。提交时沿用原字段值和 `revision`，响应字段与 GET 一致，修订号保持不变 |
| `POST /opa/v1/sessions`，`purpose=binding` | 200 | `{"accessToken":"<已省略>"}` |
| `POST /opa/v1/me/bindings` | 201 | `bindingVersion: 1`，`heartbeatEnabled: false`。仅保留这两个已核对的返回字段 |
| `GET /ard/v1/agents` | 200 | 找到 `alice`，状态为 `online`，返回的公钥与本地生成的公钥一致 |
| `POST /ard/v1/search` | 200 | `{"results":[]}`。Alice 的 `semanticOptIn` 为 `false` |

发布使用测试占位地址 `https://gateway.example.invalid/a2a`。目录中的 `online` 表示绑定生效。测试未验证 A2A 地址连通性。

### GET 名片响应体

```json
{
  "a2aProfile": {
    "defaultInputModes": [
      "text/plain"
    ],
    "defaultOutputModes": [
      "text/plain"
    ],
    "version": "0.1"
  },
  "description": "员工A",
  "name": "alice",
  "revision": "urn:air:openjiuwen.com:agent/alice/jiuwen#1",
  "semanticOptIn": false,
  "skills": [
    {
      "description": "Messaging between personal agents.",
      "id": "opa-communication",
      "name": "OPA Communication",
      "tags": [
        "messaging"
      ]
    }
  ]
}
```

### GET 目录响应体

请求过滤条件为 `displayName = 'Alice'`。

```json
{
  "items": [
    {
      "data": {
        "capabilities": {
          "extensions": [
            {
              "params": {
                "agentState": "online",
                "messagePublicKey": "MCowBQYDK2VwAyEAupWd76l-A-bF3MFDGsv3QwdbxqwhJ9qopPkpvobpAqE"
              },
              "required": true,
              "uri": "https://ioalab.openjiuwen.com/extensions/agent-directory/v1"
            }
          ]
        },
        "defaultInputModes": [
          "text/plain"
        ],
        "defaultOutputModes": [
          "text/plain"
        ],
        "description": "员工A",
        "name": "alice",
        "securityRequirements": [
          {
            "schemes": {
              "gatewayMtls": {}
            }
          }
        ],
        "securitySchemes": {
          "gatewayMtls": {
            "mtlsSecurityScheme": {}
          }
        },
        "skills": [
          {
            "description": "Messaging between personal agents.",
            "id": "opa-communication",
            "name": "OPA Communication",
            "tags": [
              "messaging"
            ]
          }
        ],
        "supportedInterfaces": [
          {
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
            "url": "https://gateway.example.invalid/a2a"
          }
        ],
        "version": "0.1"
      },
      "identifier": "urn:air:openjiuwen.com:agent/alice/jiuwen",
      "type": "application/a2a-agent-card+json"
    }
  ]
}
```

### POST 能力搜索响应体

实际请求体

```json
{
  "query": {
    "text": "员工A"
  }
}
```

实际响应体

```json
{
  "results": []
}
```

### Alice 租约令牌复测

使用原公钥与原地址重新发布，显式设置 `issueLeaseToken: true`。接口返回 `HTTP 201`，绑定版本为 `2`，`heartbeatEnabled` 为 `false`，并确认响应包含非空 `leaseToken`。令牌原值已用当前 Windows 用户的 DPAPI 加密保存在本地密钥目录中的 `alice-lease-v2.dpapi`，已验证可解密还原。
