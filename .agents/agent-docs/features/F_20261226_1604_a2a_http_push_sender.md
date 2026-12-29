---
id: F_20261226_1604_a2a_http_push_sender
title: A2A 默认 HTTP Push Notification 发送器
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [A2A/cpp-sdk]
files:
  - A2A/cpp-sdk/src/server/tasks/http_push_notification_sender.h
  - A2A/cpp-sdk/src/server/tasks/http_push_notification_sender.cpp
  - A2A/cpp-sdk/src/server/default_request_handler.h
  - A2A/cpp-sdk/include/server/http_server_builder.h
  - A2A/cpp-sdk/src/server/server_impl.cpp
  - A2A/cpp-sdk/tests/ut/server/test_http_push_notification_sender.cpp
  - A2A/cpp-sdk/docs/api/server.md
designs: []
design_note: 既有 PushNotificationSender 仅有抽象接口且 DefaultRequestHandler 未初始化实现；本次提供默认可配置的异步 HTTP 发送器并接入 HttpConfig/ServerImpl。
---

# A2A 默认 HTTP Push Notification 发送器

## 关联依据

- 设计：无独立 D；依据 issue #162 与 A2A v1.0.1 §4.3.3（Push Notification Payload / Authentication）及既有 `PushNotificationConfigStore`。
- spec：更新 `A2A/cpp-sdk/docs/api/server.md` 的配置要点与推送通知章节。
- 日期：2026-12-26。
- 实际实施范围：新增 `HttpPushNotificationSender` 与 `ValidateWebhookUrl`；`DefaultRequestHandler` 默认构造该发送器并允许通过 `HttpPushNotificationSenderConfig` 配置；`HttpConfig` 增加 5 个发送器配置字段并由 `ServerImpl` 透传。

## 实际实现与开发决策

- 异步单工作线程队列投递，避免阻塞主请求；析构在锁内设置停止标记并 notify，修复了潜在的丢失唤醒死锁。
- 请求体为 `{"task": Task}` JSON，`Content-Type: application/a2a+json`；支持 `X-A2A-Notification-Token`、根据 `authentication.schemes/credentials` 生成 `Authorization`、可选 HMAC-SHA256 `X-A2A-Signature`。
- SSRF 防护：scheme 白名单（http/https）、禁止 userinfo、解析全部 DNS 地址拒绝回环/私网/链路本地/多播/未指定/IPv4-mapped 私网；使用 `CURLOPT_RESOLVE` 固定已校验地址、禁用重定向跟随、限制超时；默认 `allowPrivateAddresses=false`，内部 webhook 可显式开启。
- `HttpPushNotificationSender` 内部类型未暴露到公共头文件；`HttpConfig` 以朴素的 5 个配置字段暴露，保持公共 ABI/依赖简单。仍保留现有 `PushNotificationSender` 抽象，测试或扩展可替换 `DefaultRequestHandler::pushSender_`。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 推送定向用例 | C++17 / GCC 13.3 / 本地 sysroot 依赖 | `./build/tests/ut/a2a_ut_test --gtest_filter='WebhookUrlValidationTest.*:HttpPushNotificationSenderTest.*'` | 4 passed | 未执行 ASAN/覆盖率构建 |
| 2026-12-26 A2A 全量单测 | 同上 | `./build/tests/ut/a2a_ut_test` | 922 passed | 未执行 ASAN/覆盖率构建与真实外部 webhook 联调 |

### 可见行为、副作用与证据有效范围

定向测试用本地回环 HTTP 服务验证 POST 路径、`Content-Type`、token/Authorization 头、任务 JSON 载荷与 HMAC 签名；验证默认配置拒绝回环目标、重试第二次成功；`ValidateWebhookUrl` 覆盖 file/ftp、回环、私网、链路本地/元数据、IPv6 回环与 userinfo 拒绝，以及显式允许私网与公网字面量通过。全量单测确认既有服务端/处理器行为不回归。

## 验证结论

- 已证明范围：默认发送器可异步投递、重试、签名与认证头注入，默认阻止私网目标，现有 A2A 单测全通过。
- 未覆盖或未通过的承诺：未做外部真实 webhook/HTTPS 联调与 ASAN 构建。
- 可支持的交付判断：满足 issue #162 的默认 HTTP 发送器与安全基线范围。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| 未提供公共头文件自定义 Sender 工厂注入 | 保持公共头不依赖内部 config store/store 实现 | 高级定制可在仓内替换 DefaultRequestHandler::pushSender_ 或后续独立设计公共接口 | 如需外部完全自定义 sender，可新增公共工厂/接口与 ABI 设计 |
| 未执行 ASAN/覆盖率与真实 HTTPS webhook 联调 | 本环境无 ASAN 构建流程/外部 webhook 服务 | 已通过本地回环 HTTP 与全量单测 | 在 CI 或测试环境补跑 `scripts/run_ut.sh` 与外部 webhook 集成测试 |
