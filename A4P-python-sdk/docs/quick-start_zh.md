# A4P Python SDK 快速开始

> 目标：在本地跑通 A4P 的非交互式 Ed25519 授权全链路——启动临时 A4P Server、注册用户凭据、发起一次 Operation Mandate 授权并完成验证。全程无需浏览器、桌面环境或硬件认证器。
>
> English: [quick-start.md](quick-start.md)

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| 操作系统 | Linux / macOS / Windows |
| Python | ≥ 3.10 |
| uv | 已安装（本仓库示例命令均以 `uv run` 运行） |

说明：本教程使用 SDK 自带的 Ed25519 签名方式。WebAuthn/passkey 演示见第 6 节的 MCP 集成示例。

## 2. 安装

```bash
cd A4P-python-sdk
uv sync
```

运行时依赖（`cryptography`、`tzdata`、`webauthn`）由 `pyproject.toml` 声明，`uv sync` 会全部就绪。

## 3. 运行 Ed25519 授权示例

```bash
uv run python examples/ed25519_authorization.py
```

脚本在一个进程内完成完整闭环：

1. 在 `127.0.0.1` 的随机端口启动临时 A4P HTTP Server；
2. 生成临时 Ed25519 密钥，为用户 `user-1` 注册凭据；
3. 为操作 `delete_note`（参数 `note_id=note-1`）发起 Operation Mandate 的 prepare；
4. 用用户私钥对 Mandate 签名，模拟用户确认；
5. 提交 complete，校验签名与操作一致性。

## 4. 预期结果

运行成功时，最后打印一段 JSON 结果，形如（每次运行的 ID 不同）：

```json
{
  "credentialId": "…",
  "approved": true,
  "operationId": "op_…"
}
```

失败时向 stderr 输出 `Ed25519 authorization example failed: …` 并以非 0 退出码结束。

## 5. 运行测试

```bash
uv run python -m pytest -q
```

覆盖单元、集成与示例三层（`tests/unit`、`tests/integration`、`tests/examples`）。

## 6. 下一步：MCP 集成示例（WebAuthn/passkey）

`examples/note_mcp_a4p/` 演示用 A4P 保护一个笔记管理 MCP Server：只有高风险工具 `delete_note` 要求 Operation Mandate 或 Intent Token。需要浏览器（Windows 需已配置 Windows Hello 登录方式），分三个终端运行：

```bash
uv sync --locked --extra demo

# 终端 1：A4P 授权服务（默认 http://127.0.0.1:8961）
uv run python examples/note_mcp_a4p/run_authorization_server.py

# 终端 2：本地用户授权服务（默认 http://localhost:8970）
uv run python examples/note_mcp_a4p/run_user_authorizer.py

# 终端 3：模拟 Agent（首次运行先执行一次 register_browser_key.py 完成 passkey 注册）
uv run python examples/note_mcp_a4p/agent_simulator.py --mode intent
```

完整步骤与排错见 [examples/note_mcp_a4p/README.md](../examples/note_mcp_a4p/README.md)；无 UI 的端到端冒烟测试可用 `uv run python examples/note_mcp_a4p/smoke_test.py`。

## 进阶阅读

- 协议规范（角色、流程、签名与验证规则）：[A4P_PROTOCOL.md](../A4P_PROTOCOL.md)
- SDK 架构与接口设计：[A4P_SDK_DESIGN.md](../A4P_SDK_DESIGN.md)
- 支付意图协议（Java / ArkTS SDK）：[A4P Java 快速开始](../../A4P-java-sdk/docs/quick-start_zh.md)

---

## 返回导航

- [返回文档首页](../../docs/README.md)
- [组件清单参考](../../docs/zh/reference/component-matrix.md)
- [生态架构说明](../../docs/zh/explanation/architecture.md)
