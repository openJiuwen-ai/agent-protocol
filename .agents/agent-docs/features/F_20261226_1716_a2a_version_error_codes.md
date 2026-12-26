---
id: F_20261226_1716_a2a_version_error_codes
title: A2A A2A-Version 校验与 JSON-RPC 错误码细分
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [A2A/cpp-sdk]
files:
  - A2A/cpp-sdk/src/transport/http_server_transport.h
  - A2A/cpp-sdk/src/transport/http_server_transport.cpp
  - A2A/cpp-sdk/src/server/jsonrpc_handler.cpp
  - A2A/cpp-sdk/src/server/server_impl.h
  - A2A/cpp-sdk/src/server/server_impl.cpp
  - A2A/cpp-sdk/tests/ut/server/test_jsonrpc_handler.cpp
  - A2A/cpp-sdk/tests/ut/server/test_server_impl.cpp
  - A2A/cpp-sdk/tests/ut/transport/test_http_server_transport_version.cpp
  - A2A/cpp-sdk/docs/errors.md
  - A2A/cpp-sdk/docs/api/server.md
designs: []
design_note: 无独立设计；在 HTTP 入口增加协议版本头校验，并将 JSON-RPC 参数/解析异常映射到标准错误码。
---

# A2A A2A-Version 校验与 JSON-RPC 错误码细分

## 关联依据

- 需求：issue #171（第二批优化建议“协议错误与版本头收口”）。
- 既有实现：`HttpServerTransport`、`JSONRPCHandler`、`ServerImpl`、`errors.md`。
- 日期：2026-12-26。

## 实际实现与决策

- 在 `HttpServerTransport` 增加 `IsSupportedProtocolVersion()`：接受默认版本 `DEFAULT_PROTOCOL_VERSION`（允许首尾空白）及缺省/空值（兼容旧客户端），拒绝其他值；`HandleJsonRpcRequest()` 在调用业务 handler / streaming 分支前校验 `A2A-Version`，不支持时返回 HTTP 200 JSON-RPC error，code 为 `VERSION_NOT_SUPPORTED_ERROR`（-32009），`data` 含 `requestedVersion` 与 `supportedVersions`，并保留全局响应头。
- `JSONRPCHandler` 引入 `ParseRequiredParams` / `ParseStreamingParams`：参数缺失、类型/字段反序列化失败统一映射为 `JSONRPC_INVALID_PARAMS`（-32602）；handler 抛出的 `std::invalid_argument` / nlohmann json 异常也映射为 Invalid params；`A2AServerError` 保持具体码（Task not found / Unsupported operation 等），未知异常仍为 Internal error。
- `ServerImpl::Start` 的请求处理拆为 `HandleRpcRequest()`：非法 JSON 返回 `JSONRPC_PARSE_ERROR`（-32700），请求结构/json 类型错误返回 `JSONRPC_INVALID_REQUEST`（-32600），其余保持 Internal error；流式参数错误由 `HandleStreamingRequest` 以 SSE/JSON-RPC error 事件返回 Invalid params。
- 同步 `docs/errors.md` 与 `docs/api/server.md`。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 A2A 定向测试 | C++17 / GCC 13.3 / /tmp/opencode/sysroot 依赖 | `./build/tests/ut/a2a_ut_test --gtest_filter='JSONRPCHandlerTest.*:HttpServerTransportVersionTest.*'` | 30 passed | 未跑跨语言官方 Python/TS SDK 互通回归 |
| 2026-12-26 A2A 全量单测 | 同上 | `./build/tests/ut/a2a_ut_test` | 927 passed（54 suites） | 未运行 ASAN/覆盖率构建 |

### 可见行为、副作用与证据有效范围

版本头为空或 `1.0` 通过，`0.9`/`2.0` 被拒且 handler 不执行，响应携带 -32009 与 version data；缺 params、params 类型错误、流式缺 params 均返回/抛出 Invalid params（-32602）；非法 JSON 返回 -32700，既有 TaskNotFound/Internal error 测试保持通过；错误响应保留全局 header 与 Content-Type。

## 验证结论

- 已证明范围：版本头支持/拒绝路径、调用前拦截、参数解析错误码细分、JSON 解析错误码、流式参数错误映射、既有行为回归。
- 未覆盖或未通过的承诺：未对官方跨语言 SDK 做双向互通回归；未对 `resolveTaskScope` 自定义认证异常新增专门 Unauthorized 映射（仍由用户抛 A2AServerError 指定）。
- 可支持的交付判断：满足 issue #171 核心验收范围。
