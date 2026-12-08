---
id: B_20261204_1540_credential_registration_auth
title: A4P HTTP 凭据注册绑定已认证用户
type: B
author: Yukuan Jia
author_email: jiayukuan@huawei.com
modules:
  - A4P-python-sdk/src/a4p
files:
  - A4P-python-sdk/src/a4p/http_server.py
  - A4P-python-sdk/src/a4p/client.py
  - A4P-python-sdk/tests/integration/test_http.py
designs: []
design_note: 落实 A4P 协议 §5.5 的部署层鉴权边界，以 HTTP 层的身份绑定修复既有注册入口。
---

# A4P HTTP 凭据注册绑定已认证用户

[GitCode #125](https://gitcode.com/openJiuwen/agent-protocol/issues/125) 指出内置 HTTP 服务会在缺少调用方身份的情况下，根据请求体的 `userId` 绑定公钥。凭据存储为同一用户支持多把公钥，因此已有凭据也无法保护该用户的注册入口。

三个 HTTP 注册入口均在执行注册逻辑前调用部署层的异步认证回调，并将请求的 `userId` 与回调返回的身份核对。缺少认证返回 401，跨用户请求返回 403。WebAuthn options 和 verify 分别检查身份，拒绝 verify 请求时保留合法用户的 challenge。进程内调用由集成方负责完成身份校验。具体接入见 [Python SDK README](../../../../A4P-python-sdk/README.md)。

Python 3.13.9 的 SDK 测试从本地 HTTP 入口覆盖缺少认证、无效认证、跨用户注册、同用户注册以及 WebAuthn 两阶段拦截，并通过凭据存储核对结果。Ed25519 示例使用临时注册 token 完成注册和 operation 授权。部署侧身份提供方和真实浏览器 passkey 注册未参与验证。

2026-12-07 检视发现，原有读取超时只覆盖收包，认证回调挂起会拖住 HTTP 连接。认证等待现在复用同一个超时值，从处理注册请求时单独计时。超时返回 503 并请求取消回调。即使回调在收到取消后还需要时间收尾，服务也会先关闭客户端连接。真实 HTTP 回归验证了超时、连接关闭、认证回调迟到返回时凭据未写入，以及后续注册成功。Python SDK 全量测试 403 项通过。

2026-12-08 额外检视指出请求 `userId` 的身份比较和传入处理器的原始值不一致。当前 Ed25519 与 WebAuthn 注册处理器会自行 trim 用户 ID，因此所述孤儿凭据在这些处理器中不会产生；HTTP 边界仍明确拒绝首尾含空白的 `userId`，以保持身份绑定口径单一。回归测试从真实 HTTP 请求覆盖重复 `Authorization` 头被拒、认证回调异常不会泄露至响应或日志，以及带空白 ID 不写入任何凭据。

Python 3.13.9 环境下，A4P Python SDK 全量测试 405 项通过。

2026-12-08 补充演示服务启动诊断。未设置或留空 `A4P_DEMO_REGISTRATION_TOKEN` 时，服务在标准错误输出警告，继续提供已有凭据的授权服务。使用独立临时目录启动真实演示进程，验证未设置和空值时均提示且注册 options 返回 401，配置有效 token 时注册 options 返回 200。
