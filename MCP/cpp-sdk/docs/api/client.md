# MCP Client API

## 创建客户端

### Streamable HTTP

```cpp
#include "mcp_client.h"
#include "mcp_type.h"

Mcp::ClientConfig config;
config.name = "MyClient";
config.version = "1.0.0";

Mcp::StreamableHttpClientConfig httpConfig;
httpConfig.endpoint = "http://127.0.0.1:8000/mcp";
httpConfig.timeout = std::chrono::milliseconds(30000);

auto client = Mcp::McpClientFactory::CreateStreamableHttpClient(
    config, httpConfig, nullptr /* 可选 AuthProvider */);
```

### stdio

```cpp
Mcp::StdioClientConfig stdioConfig;
stdioConfig.command = "/path/to/mcp-server";
stdioConfig.args = {"--stdio"};

auto client = Mcp::McpClientFactory::CreateStdioClient(config, stdioConfig);
```

## 生命周期

推荐顺序：

```
创建 → （注册回调）→ Initialize() → RPC 调用 → CloseGracefully()
```

```cpp
auto initFuture = client->Initialize();
auto result = initFuture.get();  // 阻塞等待握手完成

// ... ListTools / CallTool 等 ...

client->CloseGracefully();
```

- 所有 RPC 方法返回 `std::future<std::shared_ptr<T>>`，通过 `future.get()` 获取结果。
- 未调用 `Initialize()` 前调用 RPC 会抛出 `std::runtime_error`。
- 远端 JSON-RPC 错误在 `future.get()` 时以 `Mcp::MCPError` 抛出。
- 完整错误语义、`CallTool` 双路径与捕获顺序见 [errors.md](../errors.md)。

## 常用 RPC

| 方法 | 说明 |
|------|------|
| `Initialize()` | 握手，获取服务端能力与版本 |
| `SendPing()` | 连通性检查 |
| `ListTools(cursor)` | 列出工具（支持分页 cursor） |
| `CallTool(name, arguments, timeout, progressCallback)` | 调用工具；`arguments` 为 JSON 字符串 |
| `ListResources` / `ReadResource` | 资源列表与读取 |
| `SubscribeResource` / `UnsubscribeResource` | 资源订阅 |
| `ListPrompts` / `GetPrompt` | Prompt 列表与获取 |
| `ListResourcesTemplates()` | 资源模板列表 |
| `Complete(ref, arg, context)` | 补全建议 |
| `SetLoggingLevel(level)` | 设置服务端日志级别 |
| `GetServerCapabilities()` | 获取服务端能力 |
| `SendProgressNotification(...)` | 发送进度通知 |
| `SendRootsListChanged()` | 通知 roots 列表变更 |
| `SetSessionRecovery(config)` | 开启会话状态持久化与断线恢复（见下文） |
| `SetSessionRecoveryCallback(cb)` | 接收恢复结果（`Resumed` / `Reinitialized` / `Failed` 及列表差异） |
| `CloseGracefully()` | 关闭连接 |

## 会话状态持久化与断线恢复

默认情况下客户端的会话状态只在内存里，进程重启或断线后只能重新 `Initialize()`。配置 `SessionStore` 后，客户端会把会话状态落盘，并在重启或断线后尝试续用：

```cpp
#include "mcp_session.h"

Mcp::SessionRecoveryConfig recovery;
recovery.store = std::make_shared<Mcp::FileSessionStore>("/var/lib/myapp/mcp-sessions");
recovery.key = httpConfig.endpoint;            // 同一存储内区分不同服务端
recovery.autoReconnect = true;                 // 断线后自动重连（默认）
recovery.maxReconnectAttempts = 3;             // 放弃前的尝试次数；0 表示断线后不重试，默认 3
recovery.reconnectInterval = std::chrono::milliseconds(1000);

client->SetSessionRecoveryCallback([](const Mcp::SessionRecoveryResult& r) {
    // r.status：Resumed / Reinitialized / Failed
    // r.tools / r.resources / r.resourceTemplates / r.prompts：added / removed / changed
});
client->SetSessionRecovery(recovery);          // 必须在 Initialize() 之前
auto init = client->Initialize().get();
```

恢复流程：

1. `Initialize()` 先从存储读取候选状态（`SessionStore::Load`，按保存时间新到旧）。
2. 候选状态的协议版本受支持、且传输层能携带会话标识（Streamable HTTP 的 `Mcp-Session-Id`）时，用该会话标识发送 `ping` 探测。
3. 服务端接受 → **续用会话**（`Resumed`）：不再发送 `initialize`。探测成功后才打开承载服务端消息的 SSE 流；探测失败的候选不会留下这条流。然后重新读取 tools / resources / resource templates / prompts，与本地缓存比对并上报差异。
4. 服务端拒绝（如 HTTP 404）或没有可用候选 → **回退全量初始化**（`Reinitialized`）：正常握手并重新读取全部列表。候选已经是当前存储 key 下的状态；只有协议版本、`serverInfo.name` 和 `serverInfo.version` 都与这次握手一致，才把该状态当作上一份目录并给出差异。名字相同但版本或协议不同则不复用，差异按空对比。
5. 两种结果都会把最新状态写回存储（`SessionStore::Save`）。

断线处理：传输层上报断线后（HTTP 请求连接失败、返回 404，或 SSE 长连接失败、读超时；stdio 对端退出），客户端按 `reconnectInterval` 间隔重试，每次重试走上述恢复流程；重试 `maxReconnectAttempts` 次仍失败则上报 `Failed`。`maxReconnectAttempts` 为 0 时断线后不重试，直接上报 `Failed`（默认 3）。回调在恢复线程上调用，不要在回调里阻塞等待客户端请求，`CloseGracefully()` 会停止并等待该线程。

`SessionState`（`mcp_session.h`）保存握手结果（协议版本、capabilities、serverInfo、instructions）、会话标识以及四个列表；`FileSessionStore` 以 JSON 文件存储，key 中除字母数字、`-`、`_`、`.` 以外的字符做百分号编码，避免不同 key 落到同一文件。过长的 key 用截断前缀加完整 key 的定长哈希作为文件名，保证不超过文件系统单段名称上限。写入时先写到唯一临时文件并 `fsync`（macOS 上为 `F_FULLFSYNC`），再在同目录用 `rename(2)` 原子替换正式路径（已存在的文件会被换掉；失败则删除临时文件并抛错，原文件保持不变），然后 `fsync` 目录；`Save` 成功返回后，进程崩溃或断电也能读到完整会话状态。需要对接 Redis / 数据库时实现 `SessionStore` 接口即可（`Load` 可返回多个候选）。

注意：

- 未配置 `store` 时行为与之前完全一致（不多发 `ping`，不读取列表）。
- 持久化状态里包含服务端颁发的会话标识，`FileSessionStore` 为明文 JSON，请放在受保护目录；`AuthProvider` 持有的凭据不会被持久化，重启后由调用方重新提供。
- 列表比对通过 `tools/list` 等接口重新读取（含分页），差异通过回调上报；MCP 协议本身没有服务端增量接口。某一列表读失败、游标重复或页数超过上限时，沿用上一轮已保存的目录，不把空目录写入存储。

## 回调注册

以下回调影响 `Initialize` 时对外宣告的能力，**建议在 `Initialize()` 之前注册**：

| 方法 | MCP 协议 | 说明 |
|------|----------|------|
| `SetListRootsCallback` | `roots/list` | 客户端提供 roots 列表 |
| `SetSamplingCreateMessageCallback` | `sampling/createMessage` | 处理服务端发起的采样请求 |
| `SetLoggingCallback` | `notifications/message` | 接收服务端日志通知 |
| `SetElicitCallback` | `elicitation/create`（form） | 表单式征询 |
| `SetElicitUrlCallback` | `elicitation/create`（url） | URL 式征询 |

Sampling 示例见 `example/client_example/sampling_example/`。

## 鉴权

HTTP 客户端可传入 `std::shared_ptr<Mcp::AuthProvider>`：

```cpp
auto auth = std::make_shared<Mcp::BearerTokenProvider>("your-token");
auto client = Mcp::McpClientFactory::CreateStreamableHttpClient(config, httpConfig, auth);
```

### OAuth 2.1 客户端鉴权

SDK 提供 `Mcp::OAuth2AuthProvider`（`mcp_auth.h`），支持 Protected Resource Metadata（RFC 9728）与 Authorization Server Metadata 自动发现、PKCE（S256）授权码换取、`client_credentials`、`refresh_token` 刷新，以及 HTTP 401 时自动强制刷新并重试一次原请求：

```cpp
Mcp::OAuth2Config oauth;
oauth.resourceUrl = httpConfig.endpoint;      // 触发 /.well-known/oauth-protected-resource 发现
oauth.clientId = "my-client";
oauth.clientSecret = "my-secret";             // client_credentials / Basic 认证
// 或 PKCE 授权码流程：
// auto url = provider.BuildAuthorizationUrl("state-123");
// oauth.authorizationCode = "<callback code>";
// oauth.redirectUri = "http://127.0.0.1/callback";
// oauth.codeVerifier 由 BuildAuthorizationUrl 内部生成并保存
auto auth = std::make_shared<Mcp::OAuth2AuthProvider>(oauth);
auto client = Mcp::McpClientFactory::CreateStreamableHttpClient(config, httpConfig, auth);
```

行为约定：

- 配置了 `resourceUrl` 且未显式提供 `tokenEndpoint`/`authorizationEndpoint` 时自动发现元数据；`resource` 字段与配置不一致时拒绝。
- 所有发现/令牌端点默认必须为 HTTPS；`allowInsecureHttp=true` 仅放行回环地址（用于本地开发/测试）。
- access token 按 `expires_in` 缓存并在过期前 `refreshSkewSeconds` 刷新；`Apply()` 线程安全，并发请求共享一次刷新。
- HTTP 传输收到 401 时调用 `AuthProvider::HandleUnauthorized()`，成功刷新后使用新 token 重试原请求一次（最多一次，避免重复副作用）；刷新失败按原错误返回。
- token 只在内存中，不落盘；日志与错误信息不回显 access token/client secret。

## 配置要点

`StreamableHttpClientConfig`（`mcp_type.h`）：

| 字段 | 说明 |
|------|------|
| `endpoint` | MCP HTTP 端点 URL |
| `timeout` | HTTP 请求超时 |
| `sseTimeout` | SSE 流超时 |
| `headers` | 额外 HTTP 头 |
| `tlsConfig` | TLS 证书与校验选项 |

## 日志

- **SDK 内部日志**：`MCP_LOG` + `SetLogLevel` / `SetLogCallback`（见 `mcp_log.h`）
- **协议日志通知**：`SetLoggingCallback`（与 `MCP_LOG` 不同，见 [protocol-mapping.md](protocol-mapping.md)）

## 示例

- 完整流程：`example/client_example/tool_example/tool_example.cpp`
- 分页 ListTools、Progress、Complete：`tool_example.cpp`
- Auth：`tool_example.cpp`（`--auth`）

## 参见

- [server.md](server.md)
- [protocol-mapping.md](protocol-mapping.md)
- 头文件：`include/mcp/mcp_client.h`、`include/mcp/mcp_session.h`
