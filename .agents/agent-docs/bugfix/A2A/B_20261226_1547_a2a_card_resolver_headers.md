---
id: B_20261226_1547_a2a_card_resolver_headers
title: A2A HttpCardResolver 应用自定义请求头
type: B
author: xieyuantao7
author_email: 15822429601@163.com
modules: [A2A/cpp-sdk]
files:
  - A2A/cpp-sdk/src/client/http_card_resolver.cpp
  - A2A/cpp-sdk/src/client/jsonrpc_transport_impl.cpp
  - A2A/cpp-sdk/src/client/http_card_resolver.h
  - A2A/cpp-sdk/include/client/http_card_resolver_builder.h
  - A2A/cpp-sdk/tests/ut/client/test_http_card_resolver_headers.cpp
  - A2A/cpp-sdk/docs/api/client.md
designs: []
design_note: 修复既有 Builder 参数 httpKwargs 被标记为预留且忽略的问题，使其按文档承诺用于 Agent Card 发现请求。
---

# A2A HttpCardResolver 应用自定义请求头

## 现象与影响

`HttpCardResolverBuilder::Build` 与 `HttpCardResolver` 构造函数接收 `httpKwargs`，但 Builder/Resolver 注释均说明其被忽略；`JsonRpcTransportImpl::GetCard` 直接构造空 headers 调用 `conn_->SendMessage`，未应用任何拦截器。需要 `Authorization` 或自定义租户头的 Agent Card 端点因此无法被 SDK 发现。

## 关联设计与当前契约

无独立 D；接口依据 `A2A/cpp-sdk/docs/api/client.md` 与 `http_card_resolver_builder.h` 的 `httpKwargs` 参数说明，以及 `ClientCallInterceptor::Intercept` 的 header 注入契约。

## 根因与修复决策

- 根因：`httpKwargs_` 仅保存未消费；`GetCard` 请求路径未调用 `ApplyInterceptors`。
- 在 `HttpCardResolver::FetchCard` 中构造 `StaticHeadersInterceptor` 注入 `httpKwargs_`，前台首次拉取、缓存后台刷新与强制刷新共用该路径。
- `JsonRpcTransportImpl::GetCard` 在发送前调用 `ApplyInterceptors(METHOD_AGENT_CARD_GET, ...)`，使所有已注册拦截器对 Card 发现请求生效。
- 构造阶段校验 header 名（RFC token 字符）与值（拒绝 CR/LF/NUL），非法配置抛出 `invalid_argument` 并由 Builder 返回 `nullptr`，避免 header 注入；未改动 `A2ACardResolver` 公共接口与默认无 header 行为。
- `LibcurlConn::SendMessage` 合并自定义头时按大小写不敏感覆盖同名默认头（原 `map::insert` 会静默丢弃同名、产生重复头），并对齐静态检查：将 `StaticHeadersInterceptor` 拆分为同名独立文件与显式析构、测试辅助类先关闭监听 fd 再 join 并拆分长函数、消除 reinterpret_cast 与魔法数字。

## 回归证据与适用范围

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 定向单测 | C++17 / GCC 13.3 / 本地 sysroot 依赖（libevent/nlohmann/curl/gtest） | `./build/tests/ut/a2a_ut_test --gtest_filter='HttpCardResolver*'` | 34 passed | 未执行 ASAN/覆盖率构建（本环境使用 apt 解包依赖的本地构建） |
| 2026-12-26 A2A 全量单测 | 同上 | `./build/tests/ut/a2a_ut_test` | 920 passed | 同上；未跑官方 SDK 互通脚本 |

新增用例 `test_http_card_resolver_headers.cpp` 通过本地回环 HTTP 服务验证自定义 header 实际随发现请求发送，并验证非法 header 名/值/NUL 被 Builder 拒绝。

## 防错模式与资料同步

同步更新 `A2A/cpp-sdk/docs/api/client.md` 说明 `httpKwargs` 的生效语义与非法输入行为，并更新 Builder/Resolver 头文件注释。

## 遗留与后续

无。
