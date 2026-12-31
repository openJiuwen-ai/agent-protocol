# OPATransport 与 OPAService 接口说明

更新日期：2026-12-08

适用范围：`OPA-service` 当前穿刺实现

本文说明已实现的进程内对接契约。`OPATransport` 是抽象基类，具体实现为 `HttpOPATransport` 和 `WebSocketOPATransport`。Service 创建并持有 `self.transport`，不同协议使用相同的业务接口。

## 1. 职责边界

| Transport | Service |
| --- | --- |
| 同机/远端分流、协议收发、RPC 关联、网络身份事实提取、连接池、超时与补拉调度 | 寻址、证书到节点的身份策略、业务签名/核验、任务存储、去重、执行调度、主人确认、审计 |

同机投递进入与远端消息相同的 `on_incoming()`，免去网络和 TLS，继续执行 Service 的消息核验。

入站网络方法为 `opa.ping`、`opa.deliver`、`opa.task.sync`、`opa.file.get`。`opa.ping` 由 Transport 处理，其他方法分别分发给 Service。

## 2. 初始化配置

```python
transport: OPATransport = HttpOPATransport(config=config, handler=service)
# 或 WebSocketOPATransport(config=config, handler=service)
await transport.start()
```

`handler` 满足 `OPATransportHandler` 协议，无需继承某个具体 Service 类。构造不启动网络，需显式调用 `start()`。

| OPATransportConfig 字段 | 默认值/要求 | 用途 |
| --- | --- | --- |
| `node` | 必填 | 本节点标识 |
| `client_tls` | 必填 SSLContext | 出站客户端证书、信任根、证书链及主机名验证；要求 CERT_REQUIRED 和 check_hostname |
| `server_tls` | 监听时必填 | 入站服务端证书、信任根及客户端证书验证；要求 CERT_REQUIRED |
| `listen_enabled` | `True` | `False` 时只启动出站能力，`endpoint` 为 None |
| `host` / `port` / `peer_path` | `127.0.0.1` / `0` / `/opa/peer` | 本地监听配置，端口 0 为系统分配 |
| `connect_timeout_s` | `5.0` | 连接等待及入站节点认证预算 |
| `rpc_grace_s` | `15.0` | deliver 的短等待窗口之外的额外预算 |
| `rpc_timeout_s` | `15.0` | ping、sync、file 等调用的默认网络预算 |
| `max_inflight` | `32` | 入站处理和出站调用并发上限；同机入站也执行限流 |
| `max_message_bytes` | `1048576` | 请求及普通响应的字节上限 |
| `max_file_response_bytes` | `6000000` | 附件响应字节上限，包含 base64 与 JSON 外层 |
| `poll_interval_s` / `poll_max_interval_s` | `0.1` / `3.0` | 穿刺补拉周期与错误退避上限；正式部署应按负载调整 |
| `peer_idle_s` / `ping_interval_s` | `300.0` / `30.0` | 连接空闲回收与版本检查/WS 应用保活周期 |

`endpoint` 是启动后可读的本地监听 URL；纯客户端返回 None。正式对外注册地址由部署配置与 Service 确定。

## 3. 数据对象

```python
@dataclass(frozen=True)
class Route:
    node: str
    endpoint: str | None = None
    tls_fingerprint: str | None = None

@dataclass(frozen=True)
class PeerContext:
    node: str
    via: str
    request_id: str | None = None
    tls_fingerprint: str | None = None
```

| 字段 | 来源与含义 |
| --- | --- |
| `Route.node` | Service 寻址得到的目标节点 |
| `Route.endpoint` | 完整 https 或 wss URL；同机投递可以为空 |
| `Route.tls_fingerprint` | 目标证书 DER 字节的 SHA-256 小写十六进制摘要，无前缀；跨节点必需 |
| `PeerContext.node` | 真实证书认证得到的节点，或本地直投时的本节点 |
| `PeerContext.via` | 网络入站为 `http` / `websocket`，同机为 `local` |
| `PeerContext.request_id` | 网络 RPC id，转换为字符串；同机可以为空 |
| `PeerContext.tls_fingerprint` | 从实际 TLS 连接取得的证书指纹；同机为空 |

补拉接口使用的任务标识 `task` 为 `{"requester_agent": "alice/jiuwen@example.test", "id": "tsk_..."}`；业务 Message 内的 `task` 字段仍为任务编号字符串。Message、Receipt、分页结果均以可 JSON 序列化的 dict 传递。

## 4. Service → Transport

所有方法均为 async。

| 方法 | 入参 | 返回值 | 调用时机 |
| --- | --- | --- | --- |
| `start()` | 无 | None | Service 回调依赖准备完成后 |
| `stop()` | 无 | None | 停止收发并释放补拉、监听和连接资源 |
| `deliver(*, message, route, wait_ms=15000)` | 已签名 Message、Route、等待毫秒数 | Receipt dict | 发请求、回慢答复、更新进度、关闭任务等 |
| `ping(*, route)` | Route | `{"node": ..., "versions": ["1.0"]}` | 节点和协议兼容性检查；首次远端业务调用也会自动检查 |
| `sync_task(*, route, task, after_seq)` | Route、任务标识、非负整数游标 | `{"messages": [...], "more": bool, "state": ...}` | 单次只读补拉，不修改原任务请求 |
| `get_file(*, route, ref)` | Route、文件引用字符串 | `name`、`mime`、`size`、`sha256`、`bytes` 等字段 | 获取附件，bytes 为 base64 字符串 |
| `watch_task_sync(*, local_agent, task, route)` | 本地 Agent、任务标识、Route | None | 注册任务补拉：纯客户端慢任务、结果未知或恢复后 |
| `unwatch_task_sync(*, local_agent, task, peer_node)` | 本地 Agent、任务标识、对端节点 | None | 取消补拉；任务关闭或不再需要监视时 |

`start()`、`stop()` 可重复调用。相同补拉键重复注册不会创建多个 poller；同一键的 Route 更新会替换旧调度。键包含本地 Agent、请求方 Agent、任务号和对端节点。

`deliver()` 内根据 `route.node == config.node` 选择本地或远端；Service 不自行分叉。跨协议 scheme 不支持时明确返回错误，不探测、不自动降级重试。

## 5. Receipt 与时间语义

快速返回示例：

```json
{
  "receipt": "accepted",
  "state": {"status": "answered"},
  "reply": {"kind": "reply", "task": "tsk_example"}
}
```

上例省略 reply 的其他字段；正式业务需要返回完整已签名消息原件。

慢路径示例：

```json
{"receipt": "accepted", "state": {"status": "working"}}
```

- `receipt` 为 accepted 或 duplicate；state 和 reply 可选。
- `wait_ms` 必须为 0—30000 的整数，排除 bool。只对 request 生效，其他消息使用 0。
- 0 表示不等待最终答复，仍需等 Service 明确受理。
- 默认网络等待预算为 `wait_ms / 1000 + rpc_grace_s`。短等待结束是正常收据；网络等待超时是结果未确认。
- Service 受理、保存任务后管理后台执行。Transport 只等待收据，取消 HTTP/WS 等待不应取消已受理任务。
- 快返 reply 由发送方 Service 按 quick_reply 模式统一核验；不能再重复触发异步主人通知。
- 慢结果仍调用 deliver，使用 kind=reply/update/close 等；不增加专用答复网络接口。

## 6. Transport → Service

### 6.1 authenticate_peer

```python
async def authenticate_peer(self, *, tls_fingerprint: str) -> str:
    ...
```

输入为真实连接证书指纹；成功返回非空节点标识，失败抛 RPCError。入站认证及出站目标绑定均使用该策略。复用连接时仍核对节点状态；Service 可实现有有效期的目录缓存。

同机直投不会伪造证书或调用网络认证，直接构造本节点 PeerContext 后进入消息核验。

### 6.2 on_incoming

```python
async def on_incoming(self, *, source: PeerContext, message: dict,
                      wait_ms: int, mode: str = "deliver") -> dict:
    ...
```

| 参数 | 含义 |
| --- | --- |
| source | Transport 构造的可信节点上下文 |
| message | 已收取的业务消息；Service 执行签名、归属、权限、状态及去重检查 |
| wait_ms | 请求短等待窗口；其他消息为 0 |
| mode | Transport 入站固定为 deliver；Service 内部可复用 quick_reply / sync 模式 |

调用时机：同机直投，或网络协议及节点认证检查通过后。成功返回 Receipt，业务拒绝抛 RPCError。

Service 必须在上层明确受理并完成必要存储后返回 accepted。等待确认时可以提前返回 waiting；后台完成后保存唯一消息原件，再决定快返或反推。mode 不接受对端自报。

### 6.3 handle_task_sync / handle_file_get

```python
async def handle_task_sync(self, *, peer_node: str, task: dict, after_seq: int) -> dict:
    ...

async def handle_file_get(self, *, peer_node: str, ref: str) -> dict:
    ...
```

分别在收到 opa.task.sync 和 opa.file.get 时调用。Service 根据可信 peer_node 检查任务参与方或附件读取权限。任务分页按消息 seq 排序，每页最多 100 条，含 more；任务或文件不存在、无权访问均使用 not_found。

### 6.4 补拉进度交接

```python
async def get_sync_progress(self, *, local_agent: str, task: dict, peer_node: str) -> dict:
    ...  # {"after_seq": int, "terminal": bool}

async def apply_sync_page(self, *, local_agent: str, task: dict,
                          peer_node: str, page: dict) -> dict:
    ...  # 返回已应用后的 {"after_seq": int, "terminal": bool}
```

poller 每轮先读取 Service 游标，再通过 sync_task 获取一页，最后交给 apply_sync_page。Service 对每条消息执行同一套核验、去重和存储；成功后更新游标，推送与补拉并发只通知一次。

Transport 检查分页是否前进；任务终态且 more=false 时停止。认证、签名、格式等明确拒绝停止补拉；暂时不可达采用有上限的退避间隔。未应用的页不能推进游标。

## 7. 异常契约

Service 可抛出 `application_error(reason, detail=None, retryable=False, retry_after=None)` 生成标准 JSON-RPC error，包含 data.reason、retryable 及可选 retry_after/detail。

| Transport 向 Service 抛出的异常 | 含义 |
| --- | --- |
| NotHere | 明确拒收：目标 Agent 不在此节点。Service 刷路由后最多再投一次同一消息 |
| Undelivered | 包含 reason、outcome_unknown、retryable、retry_after |
| ProtocolError | 例如补拉分页结构异常，交由调用方处理 |
| ValueError | 本地参数不合法，尚未进行该业务投递 |
| asyncio.CancelledError | 调用方取消等待；不等于对端业务被撤销 |

明确未发送（无 endpoint、证书绑定失败等）或明确业务拒收使用 outcome_unknown=false。请求发出后超时、断连、异常响应或不能确认副作用的内部错误，保守使用 true。未知结果触发补拉，不自动重发业务。

停止 Transport 会释放本地在途等待；Service 的后台执行及持久化恢复由 Service 的生命周期管理。

## 8. 当前 Mock 的适配范围

`examples.mock_service` 实现上述回调，用内存保存任务、消息和游标。提供 Alice/Bob 同节点与 Carol 远端节点；演示快返、慢返、确认、关闭、重复消息处理、附件及路由刷新。

测试使用真实 mTLS；节点目录是静态映射。业务消息的 MOCK-SHA256 是可识别的测试摘要，不能替代正式 JCS/Ed25519。测试秘书为后台协程；opa.call/opa.call.ack 和主人通知仅构造对象，不发送到真实 AgentServer。

当前已验证的恢复是“保留同一 Service 内存数据，重启 Transport 并重新注册补拉”；完整进程崩溃恢复需要正式持久化 Service。大附件分片、多轮任务业务、完整权限与确认签名核验由后续真实 Service 集成补充。
