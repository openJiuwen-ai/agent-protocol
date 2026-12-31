# 将 OPAService 接入 Gateway

本指南面向装配插件的开发者。已能打开 OPA 面板的用户可以直接按[个人工作文件夹示例](../../examples/README.md)操作。应用、插件包和前端资源都放在实例目录中，保留宿主源码。

## 原生 Gateway 协作模式

先分清两条连接。Gateway 与 Agent Server 通过 E2A 传递工具请求、结果和授权。Gateway 之间由 OPA Service 负责消息投递。设置 `OPA_BINDING_MODE=e2a` 只影响前一条连接。

| 使用场景 | 应用入口及配置 | 跨 Gateway 通信 |
| --- | --- | --- |
| 在 OPA 面板输入组织账号、首次绑定个人工作文件夹 | [web_owner_extension.py](src/opa_gateway_plugins/web_owner_extension.py)，`personal_web: true`、`web_account_login: true` | Relay |
| 部署方预置主人身份，注入 Service 和隔离校验 | [gateway_app/extension.py](src/opa_gateway_plugins/gateway_app/extension.py)，`service_config`、`service_factory`、`verify_isolation` | 固定 Work 部署，通信由工厂装配 |
| 已有独立应用需要 Gateway 直连 | [gateway_opa](src/opa_gateway_plugins/gateway_opa/extension.py) 提供协议，应用认领 `peer_binding` | Peer SDK，不启用统一 Work 插件 |

[Work 模式选择逻辑](src/opa_gateway_plugins/collaboration/__init__.py)要求 `mode: collaboration` 和 `adapter: extensions_v2`。两种 Work 配置互斥，都拒绝 `peer_binding`。不要同时设置 `gateway.opa.enabled` 和原生协作入口，也不要把旧的 `contract_version`、`phase2` 放入 `gateway.opa_local_integration`。

### 运行依赖

当前配套环境为个人版 JiuwenSwarm 0.2.11（`c9c4335ee`）、业务 Gateway（[版本清单](../../OPA-installer/scripts/host_versions.json)固定的 `feature/OAP` 提交 `b2cdbd121`）和 Worker 依赖的 Gateway SDK（`6fe2da369`）。使用固定目标的 WebSocket Agent Server。两侧 Python 环境分开管理，避免用一个全局 `PYTHONPATH` 覆盖两份宿主依赖。

1. **Gateway 环境**　按 [pyproject.toml](pyproject.toml) 安装 `openjiuwen-opa-gateway-plugins`、同版公共包、OPA Service（内置通信模块）。使用宿主提供的 `agent_gateway` 和匹配的 E2A 依赖。个人工作文件夹中的 JavaScript 工具依赖 `quickjs-ng`。
2. **Agent Server 环境**　按 [Worker 说明](../worker/README.md)安装统一插件和请求授权扩展，启用 Work。每对实例注入相同的高熵 `OPA_BINDING_KEY`。个人 Web 使用 `OPA_BINDING_MODE=e2a`，两端同时更新密钥。
3. **实例隔离**　每个实例使用独立的配置、数据、扩展、端口和浏览器身份。只在 Gateway 设置 `OPA_WORKSPACE_HOME`，使用独占的私有绝对路径。组织密码、浏览器令牌及密钥留在受信环境中。

### 加载扩展

每个应用目录下放一份清单和对应入口。`applications/opa/extension.yaml` 取自 [gateway_app](src/opa_gateway_plugins/gateway_app/extension.yaml)。同一实例的 `extension.py` 只选上表中相应的一个入口。V2 事件包与应用一同加载，两个入口使用同一份已安装的 `opa_gateway_plugins`。

```text
<实例扩展目录>/
├── applications/
│   ├── opa/
│   │   ├── extension.yaml
│   │   └── extension.py
│   └── opa_ui/                       个人 Web 面板
│       ├── extension.yaml
│       └── frontend/dist/
│           ├── index.html
│           ├── session.css
│           └── session.js
└── packages/
    └── gateway.opa/0.1.0/
        ├── manifest.json
        └── extension.py
```

V2 包来自 [gateway_v2](src/opa_gateway_plugins/gateway_v2)，页面来自 [owner_ui](src/opa_gateway_plugins/owner_ui)。保留宿主已有扩展目录及白名单，按需加入应用。不要把整个 Python 源码树设为扩展搜索路径。

## 原生 Web 自动启用 OPA

### 个人 Web 动态登录

以下是实例配置的相关字段。将路径、端口和本机用户替换为部署值，合并到宿主现有配置。示例使用项目测试站，需事先核对并配置站点 CA。仅复制 YAML 无法替代下文的浏览器认证和前端装配。

```yaml
extensions:
  extension_dirs: /path/to/instance/extensions/applications
  install_dir: /path/to/instance/extensions/packages
  gateway:
    enabled: true
gateway:
  agent_client:
    type: opa
  opa_local_integration:
    enabled: true
    adapter: extensions_v2
    mode: collaboration
    personal_web: true
    web_account_login: true
    organization: opa-ioa.com
    registry_protocol: jsonrpc
    organization_center_url: https://opa-ioa.com:9000/opa/v1/center
    organization_center_ca_file: /path/to/trust/opa-ioa-ca.crt
    owner:
      enabled: true
      mode: authenticated
      channels: [web]
      local_user: local
    accounts: {}
    managed_bindings: {}
    send:
      relay_url: wss://opa-ioa.com:9001/opa/v1/relay
      relay_ca_file: /path/to/trust/opa-ioa-ca.crt
    workspace_setup:
      examples: /path/to/examples
      folders: /path/to/instance/personal-folders
```

- `owner.local_user` 是当前浏览器主人标识，与 `OPA_LOCAL_ACCOUNT` 相同。动态登录前 `managed_bindings` 为空。用户通过组织中心验证后，[登录流程](src/opa_gateway_plugins/native_gateway/web_login.py)根据本人账号、默认 Agent 和名片创建本次 Runtime 的身份映射。
- `workspace_setup.examples` 指向含 `meeting/`、`budget-qa/` 的示例根目录。`folders` 用于保存个人副本，和存放绑定记录、工具状态的 `OPA_WORKSPACE_HOME` 分开。首次预览并确认后，个人副本独立于示例源目录。
- 由部署方管理权限时，在 `opa_local_integration` 下用 `account_file` 指定账号配置文件的绝对路径，省略 `workspace_setup`。此时不出现首次绑定向导。账号版本、策略文件及资源发布见[手工配置说明](../../examples/README.md#外部管理策略或手工发布)。

### 本机浏览器认证和页面装配

[本机入口](src/opa_gateway_plugins/web_owner_extension.py)仅用于个人 Gateway 的回环 Web 连接。已有握手认证器时入口会拒绝覆盖。远程访问或企业认证需要单独验证宿主身份接入，不能直接对外开放这套本机认证。

1. 启动端为本次实例生成随机浏览器令牌，将其 SHA-256 十六进制摘要作为 `OPA_LOCAL_DIGEST`，并设置 `OPA_LOCAL_ORIGIN` 为实际页面来源（例如 `http://127.0.0.1:5173`）。只向获准的本机浏览器上下文写入对应的 `opa_local` Cookie。页面和 `/ws` 使用相同来源。
2. 启动端另生成 43 个字符的随机页面配对密钥（如 `secrets.token_urlsafe(32)`），用它替换实例 `frontend/dist/index.html` 中的 `__OPA_FRAME_KEY__`。在宿主 Web 静态资源的**实例副本**加载 [owner-bridge.js](src/opa_gateway_plugins/owner_ui/owner-bridge.js)，脚本的 `data-frame-hash` 填写配对密钥的 SHA-256 十六进制摘要。页面配对密钥和浏览器令牌各自独立。
3. 在同一主页面加载 [owner_panel.js](src/opa_gateway_plugins/owner_panel.js)，脚本带 `data-personal` 属性。左侧 OPA 页面和秘书待办各有入口，只有页面资源时看不到待办。
4. 打开受信浏览器，在 OPA 面板登录。`opa.session.recover` 处理状态、登录和退出。`opa.session.workspace` 处理首次绑定和重置，`opa.session.view` 查询秘书会话与日历。个人 Web 按登录代次校验请求，切换账号后重新获取状态。

### 固定 Work 部署

使用 [gateway-work.yaml](examples/gateway-work.yaml) 作为字段模板，替换示例地址、策略文件、目录和 Python 入口。移除动态登录配置。此模式使用宿主已经验证的 Web 用户，`owner.identity_mapping` 仅配置一对映射。

| 字段 | 部署方提供的内容 |
| --- | --- |
| `agent`、`policy_file` | 本人 Agent 短名和受信任的策略文件路径。不要把策略文件放入模型可访问的工作区。 |
| `service_config` | 组织、地址、状态目录及密钥引用。`policy_refs` 从本人 Agent 短名映射到名片原名，再映射到本地策略名。 |
| `service_factory` | 指向 Python 可调用对象的 `模块:函数` 字符串。Runtime 按 `factory(config=..., session_runtime=..., notifier=...)` 调用，返回服务适配器。 |
| `verify_isolation` | 同步或异步的 `verify_isolation(binding, workspace, guard)`。创建、恢复、执行秘书轮次时必须明确返回 `True`。 |

固定部署沿用 [OPARuntime](src/opa_gateway_plugins/native_gateway/runtime.py) 注册的 `opa.login`。已认证的 Web 连接提交与映射一致的 `username` 和 `password`，同一连接可用 `action=get_state` 或 `action=cancel_pending`。不得把身份凭据放入模型请求。

### Service 适配与接待关闭

[CoreAdapter](src/opa_gateway_plugins/collaboration/core_adapter/__init__.py) 把内部请求和可信上下文传给 `OPAService.dispatch(request, context)`。个人 Web 由 [configure_personal](src/opa_gateway_plugins/native_gateway/personal.py) 准备目录、策略及隔离检查。固定部署可按下面的工厂签名接入，示例中的外部对象由部署方注入。

```python
from opa_gateway_plugins.collaboration.core_adapter import CoreAdapter

def create_service(*, config, session_runtime, notifier=None):
    return CoreAdapter(
        config=config, session_runtime=session_runtime, notifier=notifier,
        agent=local_agent, records=trusted_directory, login_proof=verified_login,
        deployment=service_deployment, encrypt=encrypt, decrypt=decrypt, audit_key=audit_key,
    )
```

- 工厂的 `config` 为 Client 的 `service_config`。`deployment` 交给 Service 组装本地 Agent、名片、Center、Relay、签名和持久化依赖。登录证明需返回经核验的 `Principal` 和带时区的到期时间。
- [可信目录](src/opa_gateway_plugins/collaboration/core_adapter/directory.py)负责将模型的完整地址和 `profile_id` 对应到内部名片。模型不能用展示名指定路由。固定目录示例见 [core_peer.py](../tests/collaboration/core_peer.py)。
- 主人可用 `opa.owner.receptions` 查当前接待，用 `opa.owner.close_local` 关闭指定关系。主人删除发起会话且宿主返回成功后，Gateway 记录并向 Service 分发 `session_end`。普通断线、切换会话和 `chat.final` 不会触发删除。未确认的关闭通知需在恢复同一可信身份后重试。

## 组织中心租约心跳

组织中心负责身份、名片和在线路由。Relay 负责转发。账号登录成功后仍需确认当前 E2A 连接、Relay 和组织中心租约均有效，才可视为在线。`PersonalLogin.ready` 会核对当前连接号和 `lease_ready`。遇到 `recovering` 时，先查当前连接、站点证书、路由和租约。发现其他在线绑定时应先核对原实例，避免重复登录。

## OPA 插件与 Gateway WebSocket 直连

以下配置只用于支持 Peer SDK 的独立协作应用。统一 Work 和个人 Web 不使用这一段。Gateway 内置的基础信箱及其静态信任配置见 [Gateway Peer SDK](https://gitcode.com/openJiuwen/agent-gateway/blob/feature/OAP/docs/zh/reference/peer-sdk.md)。

直连实例在 `applications/opa_protocol` 放置 [gateway_opa](src/opa_gateway_plugins/gateway_opa) 下的清单和入口。保留应用的账号、`managed_bindings`、主人身份、接待名片和组织中心配置。删除 `send.relay_url`，通过 `peer_binding` 认领 `extensions.peer_bindings` 中的同名绑定。管理员配置地址到节点的映射。下例仅展示直连相关字段。

```yaml
gateway:
  agent_client: {type: opa}
  opa_local_integration:
    enabled: true
    adapter: extensions_v2
    mode: collaboration
    registry_protocol: jsonrpc
    organization_center_url: https://opa-ioa.com:9000/opa/v1/center
    organization_center_ca_file: D:/trust/opa-ioa-ca.crt
    peer_binding: collaboration
    send:
      node: gateway-alice
      local_accounts: [alice]
      identities: {alice: alice, tui: alice}
extensions:
  extension_dirs: D:/opa-instance-a/extensions/applications
  install_dir: D:/opa-instance-a/extensions/packages
  gateway: {enabled: true}
  peer_bindings:
    collaboration:
      owner: opa
      trust_domain: opa-ioa.com
      protocol: {id: opa, wire: legacy-frame-v3}
      identity: opa-session
      resolver:
        id: opa-with-node-map
        map: {"bob/bob-work@opa-ioa.com": gateway-bob}
      presence: opa-registry
      key_resolver: opa-registry
      signer: ed25519-local
      verifier: ed25519
      limits: {deadline_ms: 20000}
      link_auth:
        id: mtls
        ca_file: D:/trust/peer-ca.pem
        cert_file: D:/opa-instance-a/node.pem
        key_file: D:/opa-instance-a/node.key
      driver:
        id: direct-ws
        role: connect
        node: gateway-alice
        peers:
          gateway-bob:
            url: wss://127.0.0.1:19080/peer
            sha256: "<B 端叶证书 DER 的 64 位小写 SHA-256 指纹>"
```

B 端使用自己的证书、私钥、扩展目录和账号。将 resolver.map 改为 A 的地址指向 gateway-alice。B 的 driver 配置如下，双方在同一条连接上收发。跨机器时填写可达地址，并匹配证书中的主机名或 IP。

```yaml
driver:
  id: direct-ws
  role: listen
  node: gateway-bob
  url: wss://127.0.0.1:19080/peer
  peers:
    gateway-alice:
      sha256: "<A 端叶证书 DER 的 64 位小写 SHA-256 指纹>"
```

在两端核对协议提供者、绑定名称和对端证书。先启动监听端，再启动连接端。连接建立后仍需验证身份、路由和业务回执。

## 接入检查

| 现象 | 优先检查 |
| --- | --- |
| 没有 OPA 导航项 | 检查应用搜索目录、`opa_ui/extension.yaml`、`frontend/dist` 和扩展白名单。 |
| 页面存在，登录无响应 | 核对应用入口、浏览器 Cookie 和 Origin、父页面脚本、iframe 配对摘要与 `/ws`。 |
| 用户已登录，Agent 未在线 | 核对默认 Agent、Relay、组织中心租约和 E2A 连接。 |
| 没有首次绑定向导 | 核对 `workspace_setup`、`OPA_WORKSPACE_HOME`、`account_file`，以及同一账号版本是否已有绑定或策略。 |
| 有待办但批准后没有回复 | 检查决定交付和原工具消费状态，再查任务回执。不要重复点击或自动重发。 |
| 工具不可用 | 核对 Worker 的 Work 插件、`opa_bindings` 扩展、密钥与绑定模式，再查当前名片和任务授权。 |

[个人 Web 测试](tests/test_personal_runtime.py)覆盖动态登录、工作文件夹和身份隔离。[月视图测试](tests/test_owner_views.py)覆盖账号与数据源。真实联调还需独立验证浏览器身份、组织中心、Relay、模型和跨端回执。
