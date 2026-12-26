# A2A Client API

## 发现 Agent Card

### HTTP Card Resolver（推荐）

```cpp
#include "client/http_card_resolver_builder.h"

std::string baseUrl = "http://127.0.0.1:8888";
auto resolver = A2A::Client::HttpCardResolverBuilder::Build(baseUrl, "/.well-known/agent-card.json");

auto cardFuture = resolver->GetAgentCard();
A2A::AgentCard card = cardFuture.get();
```

默认路径为 `/.well-known/agent-card.json`（A2A 标准推荐方式）。

构造参数 `httpKwargs` 为**预留参数**：当前版本的发现请求不携带这些 headers（传入值被忽略），待后续版本接入；请勿依赖其生效。

### Agent Card 签名校验（可选）

A2A v1.0.1 允许 Agent Card 使用 JWS 签名。通过 `AgentCardSignatureConfig` 开启校验后，发现请求会解析 `signatures`，并对响应原始 JSON 文档（保留未建模字段，去除 `signatures` 后）按 RFC 8785 (JCS) 规范化验签；至少一个签名使用受信任公钥（按 `kid` 匹配）且算法受支持（`ES256` / `EdDSA`）才接受该 Card，否则发现失败且不写入缓存。默认关闭以保持兼容。

```cpp
A2A::Client::AgentCardSignatureConfig signatureConfig;
signatureConfig.requireSignature = true;
signatureConfig.trustedKeys["key-1"] = "-----BEGIN PUBLIC KEY-----\n...\n-----END PUBLIC KEY-----";

auto resolver = A2A::Client::HttpCardResolverBuilder::Build(
    baseUrl, "/.well-known/agent-card.json", {}, cacheConfig, signatureConfig);
```

`requireSignature=true` 时 `trustedKeys` 不能为空，否则 `Build()` 返回 `nullptr`；`jku` 不会自动远程拉取，公钥必须通过可信配置提供。校验失败返回发现错误且不缓存未验证 Card。

`GetAgentCard` 可选参数：相对路径与发现超时（秒）：

```cpp
// 指定 10s 发现超时（默认 60s，0 = 默认值）
auto cardFuture = resolver->GetAgentCard(std::nullopt, 10);
```

`GetAllAgentCards(timeout)` 同样接受发现超时形参，语义与默认值相同。

### Card 缓存（TTL）

Agent Card 在 Agent 运行期间通常是静态的，高频 Discover（如轮询式任务状态检查）重复拉取同一卡片是纯网络开销。可通过 `CardCacheConfig` 为 resolver 开启 TTL 缓存（**默认关闭**，保持既有行为不变；`enabled` 时要求 `ttl > 0` 且 `maxEntries > 0`，非法组合按缓存禁用处理并记录 WARN，不会静默退化）：

```cpp
A2A::Client::CardCacheConfig cacheConfig;
cacheConfig.enabled = true;
cacheConfig.ttl = 60;                              // 缓存有效期，单位秒，默认 60
cacheConfig.maxEntries = 64;                       // 条目上限，默认 64
cacheConfig.refreshRetryInterval = 1000;           // 刷新失败重试退避基数，单位毫秒

auto resolver = A2A::Client::HttpCardResolverBuilder::Build(baseUrl, cardPath, {}, cacheConfig);
```

行为约定：

- **短连接**：card 发现是一次性 HTTP GET，每次请求按 `baseUrl + 相对路径` 建立独立连接，响应后立即拆链；resolver 构造时不建链；
- **路径分键**：`GetAgentCard` 的路径实参拼入发现地址，不同路径分别缓存；超过 `maxEntries` 时按刷新次序淘汰最久未刷新条目（O(1)，不依赖时钟精度）；
- **未过期命中**：直接返回缓存卡片，不发起 HTTP 请求；
- **未命中合并**（single-flight）：同 key 并发未命中共享同一次网络请求，冷启动不放大请求数；
- **过期命中**（stale-while-revalidate）：立即返回旧卡片，同时后台异步刷新（同 key 去重）；
- **失败退避**：后台刷新失败时保留旧条目并按指数退避重试（基数 `refreshRetryInterval`，封顶 32 倍，成功后清零；0 = 每次过期命中即重试），持续故障时不会形成重试风暴；
- **强制刷新**：`A2ACardResolver::ForceRefresh()` 失效指定路径缓存，并**发起独立的新网络请求**（不合并进该 key 进行中的 single-flight 请求），同时使进行中的后台刷新与前台请求失效——旧请求结果既不写回缓存、也不覆盖新值。超时语义与 `GetAgentCard` 一致：支持按次传入超时（秒），传 0 使用 SDK 默认 60s。默认实现直接转发 `GetAgentCard`，无缓存语义的 resolver 无需单独覆写；
- **失败不缓存**：传输错误或非卡片响应不写缓存，下次调用继续走网络；
- **并发安全**：缓存读写由 `std::shared_mutex` 保护；所有 worker（前台 single-flight、后台刷新，以及缓存关闭时的发现请求）在 resolver 析构时收尾，请求尚未完成时析构会阻塞（每类 worker 各有超时上界）。

## 创建客户端

```cpp
#include "client/client_factory.h"
#include "client/client.h"

A2A::Client::ClientConfig config;
config.streaming = false;  // 非流式 message/send
config.polling = false;

auto client = A2A::Client::ClientFactory::Create(card, config);
```

也可传入自定义 `ClientTransport` 或 `ClientCallInterceptor` 列表，见 `client_factory.h`。

## 生命周期

推荐顺序：

```
解析 AgentCard → 创建 Client → （注册 Consumer / Interceptor）→ RPC 调用 → Close()
```

```cpp
// 发送消息（非流式）
std::mutex mtx;
std::condition_variable cv;
bool done = false;

client->SendMessage(msg, nullptr, [&](const A2A::Client::ClientEvent& ev,
    const A2A::AgentCard&) {
    // 处理 Message / A2AError / Task 更新
    std::lock_guard<std::mutex> lock(mtx);
    done = true;
    cv.notify_one();
}).get();

client->Close();
```

- 多数 RPC 返回 `std::future`；通过 `future.get()` 等待完成或捕获异常。
- 远端 JSON-RPC 错误在 `future.get()` 时以 `A2A::A2AClientException` 子类抛出。
- 完整错误语义见 [errors.md](../errors.md)。

## 常用 RPC

| 方法 | 说明 |
|------|------|
| `GetCard()` | 获取 Agent Card（JSON-RPC `GetAgentCard` 或经传输层） |
| `SendMessage(msg, ctx, handler, timeout)` | 发送消息（`SendMessage` / `SendStreamingMessage`） |
| `GetTask(params)` | 查询任务（`GetTask`） |
| `ListTasks(params)` | 异步列出调用者可见的任务，返回 `std::future<ListTasksResponse>` |
| `CancelTask(params)` | 取消任务（`CancelTask`） |
| `Resubscribe(params, ctx, handler)` | 重新订阅任务事件（`SubscribeToTask`） |
| `SetTaskPushNotificationConfig` 等 | 推送通知配置 CRUD |
| `AddEventConsumer(c)` | 注册全局事件消费者 |
| `AddRequestMiddleware(m)` | 注册请求拦截器 |
| `Close()` | 关闭客户端并释放资源 |

## 流式消息

```cpp
A2A::Client::ClientConfig config;
config.streaming = true;

auto client = A2A::Client::ClientFactory::Create(card, config);

client->SendMessage(msg, &ctx, [](const A2A::Client::ClientEvent& ev,
    const A2A::AgentCard& agentCard) {
    // 可能多次回调：Task + StatusUpdate / ArtifactUpdate
}, 0);
```

流式示例见 `examples/streaming_client.cpp`。

## 回调与事件

`ClientEvent` 类型：

```cpp
std::variant<Message, A2AError, std::pair<Task, UpdateEvent>>
```

| 组件 | 说明 |
|------|------|
| `Consumer` | 全局事件回调 |
| `ResponseHandler` | 单次 `SendMessage` / `Resubscribe` 的响应回调 |
| `ClientCallContext` | 每请求的 `state` / `headers` |

## 配置要点

`ClientConfig`（`client/client.h`）：

| 字段 | 说明 |
|------|------|
| `streaming` | 是否使用 `SendStreamingMessage` |
| `polling` | 非流式时是否轮询任务状态 |
| `supportedTransports` | 客户端支持的传输标签 |
| `acceptedOutputModes` | 接受的输出模式 |
| `pushNotificationConfigs` | 默认推送通知配置 |
| `timeoutSeconds` | 非流式请求总超时（秒，默认 300；<=0 用 SDK 默认值） |
| `streamingIdleTimeoutSeconds` | 流式空闲超时（秒，默认 60）：相邻数据到达的最大间隔；流式请求无总时长上限 |

## 超时语义

超时参数以**秒**为单位，`0` 表示使用默认值。所有超时共享 **1800s 上限**：配置或传入更大的值会按上限截断（记 WARN 日志），不会导致客户端创建失败。每个阶段独立控制：

| 阶段 | 配置入口 | 默认值 | 语义 |
|------|----------|--------|------|
| AgentCard 发现 | `A2ACardResolver::GetAgentCard(path, timeout)` / `GetAllAgentCards(timeout)` | 60s | 发现请求总超时 |
| TCP/TLS 连接 | 传输层内部（`LibcurlConn`） | 30s | 连接建立超时 |
| 非流式请求 | `ClientConfig::timeoutSeconds`，可被每次调用的 `timeout` 形参覆盖 | 300s | 请求总超时（含等待响应） |
| 流式空闲 | `ClientConfig::streamingIdleTimeoutSeconds`，可被 `SendMessage`/`Resubscribe` 的 `timeout` 形参覆盖 | 60s | 相邻数据到达的最大间隔，超时断开流 |

超时发生时通过 `A2AClientTimeoutError`（code `-32101`）抛出，错误消息携带阶段与已耗时，例如：

```
request timed out [stage=stream-idle, idle=60023ms, elapsed=60023ms]
request timed out [stage=waiting-response-body, elapsed=300012ms]
```

超时行为可用自带桩服务的示例直接验证（无需真实 server）：

```bash
./output/bin/timeout_client   # 退出码 = 失败场景数，0 = 全部通过
```

该示例内置"只 accept、永不回包"的 TCP 桩，覆盖发现超时、非流式 per-call/config 超时、流式空闲超时（config/per-call）共 5 个场景，见 `examples/timeout_client.cpp`。

> **与服务端回收预算的配套**：流式空闲超时只管客户端这一端。服务端对 in-flight 请求另有独立的静默预算（`HttpConfig::requestTimeoutSeconds`，默认 1800s），静默超过该值服务端会主动关闭连接。预期单步长时间无输出的 agent 任务需两端同时调大，只调大一端时另一端仍会先切断流（表现为 `A2A_TRANSPORT_EXCEPTION` 或 `stream-idle` 超时）；1800s 上限为本 SDK 客户端的硬上限，更长的静默需搭配超时配置更宽的第三方客户端。详见 [server.md - 连接回收与客户端超时的配套关系](server.md#连接回收与客户端超时的配套关系)。

## 日志

- **SDK 内部日志**：`A2A_LOG` + `SetLogLevel` / `SetLogCallback`（见 `a2a_log.h`）
- **协议数据**：`ClientEvent` 中的 `Message`、`A2AError`、任务更新（见 [protocol-mapping.md](protocol-mapping.md)）

## 示例

- 完整流程：`examples/helloworld_client.cpp`
- 流式：`examples/streaming_client.cpp`
- 冒烟脚本：`scripts/run_example.sh`

## 参见

- [server.md](server.md)
- [protocol-mapping.md](protocol-mapping.md)
- 头文件：`include/client/client.h`
