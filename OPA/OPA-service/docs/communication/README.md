# OPATransport：同机与跨 Gateway 通信穿刺

本项目实现 OPAService 内部的统一投递模块 `OPATransport`。公共逻辑由抽象基类提供，HTTP 和 WebSocket 绑定分别由 `HttpOPATransport`、`WebSocketOPATransport` 实现，两者运行同一套业务流程与契约测试。

网络收发、双向 TLS、实际连接上的证书指纹校验、JSON-RPC、同机分流及补拉调度是真实实现。组织中心、业务签名、Service 存储、秘书执行、主人确认和 E2A 均为测试替身；没有接入真实 Gateway 或 AgentServer。

## 1. 运行

环境：Python 3.11+、uv、系统 `openssl` 命令。运行依赖保持为 aiohttp 3.14.5，HTTP 和 WebSocket 共用该依赖。

如果 Windows 上的 OpenSSL 找不到默认配置，请将当前终端的 `OPENSSL_CONF` 指向该安装附带的 `openssl.cnf`。

在仓库的 `OPA-service` 目录执行：

```bash
uv sync --extra test
uv run --extra test python -m examples.run_demo
```

默认依次运行 HTTP 和 WebSocket。只运行一种：

```bash
uv run --extra test python -m examples.run_demo --protocol http
uv run --extra test python -m examples.run_demo --protocol websocket
```

HTTP 使用 **HTTPS POST + JSON-RPC**，WebSocket 使用 **WSS + JSON-RPC**，路径均为 `/opa/peer`。演示临时生成测试 CA 和客户端/服务端证书，监听系统分配的本机端口，结束后清理临时证书和通信资源。

每种协议验证以下流程：

1. Alice → Bob：同一 Gateway 内异步直投，零网络请求。
2. Mock `opa.call` → Alice Service → Transport → Carol Service：快速结果随原 RPC 的 `Receipt.reply` 返回，再构造 Mock `opa.call.ack`。
3. 短等待结束后先返回 `accepted`，秘书后台继续运行，随后反向 `opa.deliver(reply)`；Alice 只收到一次模拟通知。
4. 模拟主人确认：返回 `waiting`，手动确认后继续执行并发送答复。
5. 发送 `opa.deliver(close)`，结束 Mock 任务。
6. 过期的本地路由收到 `not_here`，Service 刷新一次后切到跨 Gateway 投递。
7. 使用 `opa.file.get` 读取授权附件。
8. 个人 Gateway 不监听入站端口，通过 `opa.task.sync` 拉回慢任务答复。

正常输出包含各流程的 `PASS`，最后确认请求、入站处理和补拉调度均已清理。

## 2. 两个独立进程

终端一启动 Carol：

```bash
uv run --extra test python -m examples.run_carol --protocol http --port 8872
```

终端二启动 Alice：

```bash
uv run --extra test python -m examples.run_alice --protocol http \
  --carol-url https://127.0.0.1:8872/opa/peer \
  --text "请帮我查看预算"
```

WebSocket 使用两端相同的 `--protocol websocket`，目标地址改为 `wss://127.0.0.1:8872/opa/peer`。

这组脚本验证跨进程快速答复，默认共用项目中的 `.demo-tls` 测试证书目录，也可通过两端相同的 `--tls-dir` 指定目录。测试证书有效期为 7 天，过期后移除测试证书目录重新生成。Alice 完成后退出；Carol 用 Ctrl+C 停止。证书生成通过文件锁协调，私钥权限为 0600。

## 3. 模块结构

```mermaid
flowchart TB
    S[OPAService] --> T[OPATransport 抽象基类]
    T --> D{route.node == 本节点}
    D -->|是| L[进程内异步直投]
    L --> H[Service.on_incoming]
    D -->|否| IO[协议实现的 _request_peer]
    IO --> HTTP[HttpOPATransport]
    IO --> WS[WebSocketOPATransport]
    HTTP --> R[对端公共 RPC 分发]
    WS --> R
    R --> RH[对端 Service 回调]
```

| 模块 | 职责 |
| --- | --- |
| `opa_service.communication.transport` | 抽象基类、统一投递、同机/远端分流、Peer 方法分发、错误映射、生命周期 |
| `opa_service.communication.http_transport` | HTTPS POST 接收和发送，按请求关联响应 |
| `opa_service.communication.websocket_transport` | WSS 连接池、异步读循环、并发 RPC、应用 ping、断连与晚到响应处理 |
| `opa_service.communication._aiohttp_io` | 双协议共用的 TLS 资源、监听、真实连接的证书 pinning、空闲回收 |
| `opa_service.communication.sync_poller` | 补拉调度与分页；游标及消息验证交给 Service |
| `opa_service.communication.contracts` | Route、PeerContext、OPATransportConfig、OPATransportHandler |
| `opa_service.communication.rpc` / `opa_service.communication.errors` | 公共 JSON-RPC 编解码、协议错误与投递结果 |
| `examples.mock_service` | 静态目录、内存任务/消息、模拟执行、确认和业务去重 |
| `examples.mock_e2a` | 手动生成 `opa.call`，返回模拟 `opa.call.ack` |
| `examples.tls_fixtures` | 本地测试证书生成及 SSLContext 装配 |

不继承 Gateway BaseChannel，不经过 ChannelManager，不增加 AgentServer 侧独立通信客户端。当前没有保留旧类名兼容别名。

## 4. 核心行为

### 统一投递与返回值

Service 调用 `deliver(message=..., route=..., wait_ms=15000)`。消息应已由 Service 签名，Transport 不修改消息、不重新签名。

- 快路径：返回 `{"receipt":"accepted","state":...,"reply":...}`。
- 慢路径：返回 `{"receipt":"accepted","state":...}`；后续通过反向 `opa.deliver` 或只读 `opa.task.sync` 获取结果。
- 重复消息：Service 可返回 `{"receipt":"duplicate"}`。
- `wait_ms` 为 0—30000 的整数，只对 request 生效；0 仍需等 Service 明确受理。
- 默认网络预算为等待窗口加 15 秒。Service 管理已受理后台任务，HTTP/WS 请求取消不代表业务被撤销。

### mTLS 和协议选择

网络来源由 TLS 层的真实证书确定，入站交给 `authenticate_peer(tls_fingerprint=...)` 识别节点。出站在实际连接写入请求前核对证书指纹、节点绑定，保留 TLS 证书链及主机名验证。测试中的节点映射是 Mock，TLS 握手及指纹校验是真实的。

首次访问路由时调用 `opa.ping` 核对节点及版本，默认 30 秒后更新版本缓存；WSS 空闲连接每 30 秒执行应用 ping，两种绑定默认 5 分钟无业务使用后回收连接资源。路由键包含 node、endpoint 和 fingerprint，改变路由不会沿用旧路由的连接条目。

每个实例装配一种协议，不自动探测或跨协议重试。HTTP 实例只接受 https 路由，WebSocket 实例只接受 wss 路由。

### 错误与恢复

`NotHere` 交给 Service 刷新路由，最多重投一次同一消息原件。超时或响应损坏等结果未知的失败使用 `Undelivered.outcome_unknown=True`，注册只读补拉；不自动重发业务请求。

Transport 的补拉任务保存在内存。Service 维护游标，补拉页验签、去重、应用成功后才推进；终态且分页取完后停止。重启 Transport 后可以根据 Service 保留的任务重新注册补拉。当前 Mock 数据不落盘，整个进程退出后不能恢复。

### 范围与限制

| 部分 | 当前实现范围 |
| --- | --- |
| HTTP / WebSocket / mTLS / 指纹 pinning | 真实实现并通过本机集成测试 |
| 同机直投、快返、反向消息、补拉、附件 RPC | 真实 Transport 调用；配套 Service 行为为 Mock |
| 消息签名 | 明确标记为 `MOCK-SHA256` 的测试摘要；不是 JCS/Ed25519 |
| 业务身份、去重、任务状态 | 静态/内存示范，未实现正式协议全部核验、事务及状态转换 |
| 秘书与 E2A | 模拟后台任务、人工触发确认、内存通知；没有模型或真实会话 |
| 多轮追问 | 当前 Mock 仅支持每任务一轮 request；Transport 能传递协议消息 |
| 文件 | 授权读取的内存附件；请求默认 1 MiB、附件响应默认 6 MB，未实现大文件分片 |
| 生产装配 | 尚未接入 Gateway、组织中心、证书轮换服务和持久化数据库 |

## 5. 验证

```bash
uv run --extra test python -W error::ResourceWarning -m pytest tests/test_transport_contract.py -v
```

测试对 HTTP 和 WebSocket 运行相同的公共契约，并增加协议特有检查。覆盖同机直投、快返/慢返、确认、关闭、取消后继续执行、响应丢失补拉、分页与去重、路由漂移、mTLS/证书身份、版本检查、过载、连接复用、重定向拒绝及停止清理。

2026-12-08 验证结果：80 项测试通过；两种协议的一键流程演示通过；Alice/Carol 两个独立进程的快速答复及正常退出均通过。

接口参数、回调和异常的详细说明见 [OPATransport-Service-接口说明.md](OPATransport-Service-接口说明.md)。
