# Gateway 集成测试与旧版冒烟样例

业务 Gateway 使用 b2cdbd121，Worker SDK 使用 6fe2da369，见[原生接入](../../GATEWAY_INTEGRATION.md#原生-gateway-协作模式)。以下仅记录历史环境，当前分支不再提供旧版安装。

以下命令从 Gateway 根目录执行。先在 PowerShell 中设置 `$env:OPA_DESIGN_ROOT` 为独立 OAP-design 检出的绝对路径，无需将本仓放入 Gateway。

## 安装 .venv 并运行

先设置 `$env:OPA_JIUWENSWARM_VERSION = '0.2.9'`，再按 [OPA 接入指南](../../GATEWAY_INTEGRATION.md)准备 Python 3.12、`uv` 和独立 OPA 源码。在仓库根目录的 PowerShell 中执行：

```powershell
uv pip install --python .\.venv\Scripts\python.exe -r $env:OPA_DESIGN_ROOT/OPA-service/tests/mock_org_center/requirements.txt
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py
```

`uv sync` 会在仓库根目录创建 `.venv` 并安装 Gateway 和开发依赖，其中包括路由测试所需的 pytest。第二条命令补齐模拟注册中心的依赖。运行时直接使用 `.venv` 的 Python 即可，无需激活环境。安装阶段需要能访问项目依赖源。

默认运行全部五个本地场景。指定 `--scenario` 可以单独运行，重复传入该参数可以组合场景。

## 1. 同网关投递

启动一个 Gateway、一个模拟 AgentServer 和一个模拟注册中心。Alice 从 TUI 发起聊天，AgentServer 通过原生 ClientTool 中断调用 `opa_find`，Gateway 按账号查询 Bob 的名片并恢复会话。Alice 用名片调用 `opa_send`，Gateway 本地直投、创建 Bob 的秘书会话，然后关闭会话。TUI 客户端断言最终收到 `Hello Alice`。

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py --scenario same-gateway
```

成功标志为 `PASS [same Gateway]`。

## 2. 双网关投递

启动两个 Gateway、两个模拟 AgentServer 和一个共享模拟注册中心。使用临时 Ed25519 密钥为 Alice 和 Bob 提供消息公钥。验证 Gateway A 查找 Bob 后，通过使用临时证书的回环 mTLS WebSocket `/opa/peer` 向 Gateway B 投递，Gateway B 验签、创建和关闭 Bob 的秘书会话，Alice 通过原请求收到签名答复。覆盖跨网关快路径。

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py --scenario two-gateways
```

成功标志为 `PASS [two Gateways]`。两个 Gateway 的进程日志和模拟注册中心的返回值保存在终端打印的 `Logs:` 目录。

## 3. 秘书工具与任务生命周期

使用真实 OPAService、E2A 秘书工具桥接和 SQLite，以及脚本模拟的 AgentServer 和主人确认回调。验证 `opa_notify` 生成确认请求、发件人无法代批、收件人批准后秘书恢复执行。验证 `opa_ask` 将任务转为 `input_required` 并抑制本轮普通终稿，`opa_task` 可读取补问，补发内容沿用同一个秘书会话。另开一个待补问任务，验证 `opa_close` 通知收件端并关闭会话。

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py --scenario secretary
```

成功标志为 `PASS [secretary tools]`。主人确认通过测试回调提交。

## 4. 原生工具流与 Web 入口

使用 pytest 验证主人身份、原生 ClientTool 中断恢复、秘书会话和 Web 入口拒绝内部 ACK 的行为。

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py --scenario routing
```

成功时 pytest 报告全部通过，进程退出码为 0。

## 跨网关异步答复与重启补拉

使用真实 WSS、临时双向 TLS 证书和 SQLite，验证短等待快返、慢任务反推、回执丢失、纯客户端重启补拉，以及重复答复只更新任务和通知一次。

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py --scenario peer-async
```

成功标志为 `PASS [peer async]`。

## 5. 旧 REST 登录兼容性测试

此用例仅适用于显式指定的旧协议 HTTPS 测试环境。正式站使用 [Center JSON-RPC](../../../../docs/OPA-center/README.md)，请勿将其填入此用例。预先在当前 PowerShell 会话设置 `OPA_SMOKE_ALICE_PASSWORD` 和 `OPA_SMOKE_BOB_PASSWORD`，并准备注册中心的 CA PEM。脚本直连 HTTPS，调用 `POST /opa/v1/sessions` 并核对两个账号均收到 `accessToken`，终端只打印账号和状态码。**绑定登录会更新两个测试账号的发布访问令牌。**

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py --scenario live-registry `
  --registry-url $env:OPA_TEST_REGISTRY_URL `
  --registry-ca $env:OPA_TEST_REGISTRY_CA
```

成功标志为 Alice 和 Bob 各出现一条 `PASS [live registry]`。此场景验证登录与令牌签发。

## 6. 已部署 Gateway 探针

将地址替换成已经部署的测试 Gateway 的 TUI 地址。测试环境须预先配置 Alice、Bob、可用的 OPATool 链路，以及 Bob 返回 `Hello Alice` 的测试行为。探针发送一轮 TUI 聊天并断言最终答复。用于多 Pod 环境时，通过部署端日志确认处理实例和 ACK 的目标 Pod。

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/gateway/tests/integration/run_smoke.py --scenario deployed-gateway `
  --deployed-gateway-ws wss://gateway.example/tui
```

成功标志为 `PASS [configured deployment]`。

## 模型工具调用测试

测试加载 OPATool 的 SKILL.md，只向模型暴露当前会话角色允许的工具。它检查精确查找、能力搜索、完整名片透传、`wait_ms=0`、任务号复用、秘书补问和答复确认。目录、发送和确认结果来自测试夹具，测试不会执行真实 OPA 操作。

先用脚本响应检查测试驱动和参数校验：

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/worker/tests/model_skill_smoke.py --self-test
```

测试真实模型时，使用支持工具调用的 OpenAI 兼容 Chat Completions 端点。将地址和模型名称替换成实际配置。端点如需认证，在当前 PowerShell 会话设置 `OPA_SMOKE_MODEL_API_KEY`。

```powershell
.\.venv\Scripts\python.exe $env:OPA_DESIGN_ROOT/OPA-client/worker/tests/model_skill_smoke.py `
  --base-url https://model-gateway.example/v1 `
  --model your-tool-calling-model
```

每个通过的工具调用打印一条 PASS。没有工具调用、工具选错、参数不符合 schema、发送时未传完整名片或任务号有误，都会以非零状态退出。
