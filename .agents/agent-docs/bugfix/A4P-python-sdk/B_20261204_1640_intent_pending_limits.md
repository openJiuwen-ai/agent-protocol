---
id: B_20261204_1640_intent_pending_limits
title: 限制 A4P Intent 待完成授权的容量与有效期
type: B
author: Yukuan Jia
author_email: jiayukuan@huawei.com
modules:
  - A4P-python-sdk/src/a4p
files:
  - A4P-python-sdk/src/a4p/intent/service.py
  - A4P-python-sdk/src/a4p/errors.py
  - A4P-python-sdk/src/a4p/__init__.py
  - A4P-python-sdk/src/a4p/http_server.py
  - A4P-python-sdk/tests/integration/test_intent_authorization.py
  - A4P-python-sdk/tests/integration/test_http.py
  - A4P-python-sdk/tests/unit/test_types_and_keys.py
designs: []
design_note: 在既有 Python SDK 授权流程中限制待完成状态的生命周期和容量。
---

# 限制 A4P Intent 待完成授权的容量与有效期

[GitCode #126](https://gitcode.com/openJiuwen/agent-protocol/issues/126) 中，成功准备的 Intent 授权在完成前一直保留整个原始请求和 mandate，缺少过期回收和容量限制。

每个 Python SDK 服务实例最多保留 128 条待完成的 Intent 授权。条目在 mandate 到期或经过 10 分钟时失效，取较早者。10 分钟上限使用单调时钟计算。满额时，HTTP prepare 返回 503 和 `INTENT_PENDING_LIMIT_REACHED`。容量检查、过期清理和完成占位共用一把锁，正在验签的请求继续占用名额直到完成。有效期内的验签失败可以重试。

以 `upstream/develop` 的 `9e9a8ea` 为基线，在 Python 3.13.9 环境运行 SDK 全量测试，406 项通过。回归覆盖两种过期条件、容量释放、并发 prepare、有效重试、验签期间过期以及真实 HTTP 503 响应。范围为 Python SDK 的进程内服务及 HTTP 入口。

2026-12-08 检视发现，prepare 用去掉首尾空白的 `userId` 查询凭据，但待完成记录保留了原始值，导致 complete 对这类请求验签失败。现在查询凭据、待完成记录、验签和 token 签发共用 prepare 归一化后的 `userId`。新增 Ed25519 签名授权回归，验证带首尾空白的 ID 能完成授权，并用归一化的 ID 校验签发的 token。SDK 全量测试 407 项通过。

2026-12-09 补齐包顶层 `IntentPendingCapacityError` 导入及 `__all__`，使公开 prepare 的容量异常可按现有协议异常约定捕获。容量回归改为从包顶层导入，新增公共导出回归确认顶层类型与错误模块定义一致，并已加入 `__all__`。SDK 全量测试 408 项通过。
