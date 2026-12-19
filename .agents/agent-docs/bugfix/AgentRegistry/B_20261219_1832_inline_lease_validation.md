---
id: B_20261219_1832_inline_lease_validation
title: 创建数据集前校验内联心跳租约范围
type: B
author: pengmoubuaixuexi
author_email: 89924540+pengmoubuaixuexi@users.noreply.github.com
modules:
  - AgentRegistry/a2x_registry
files:
  - AgentRegistry/a2x_registry/backend/routers/dataset.py
  - AgentRegistry/a2x_registry/register/store.py
  - AgentRegistry/tests/heartbeat/test_inline_lease_config.py
  - AgentRegistry/docs/backend_api.md
designs: []
design_note: 复用已有的租约范围约束，修正参数校验与目录创建的顺序。
---

# 创建数据集前校验内联心跳租约范围

[GitHub #312](https://github.com/openJiuwen-ai/agent-protocol/issues/312) 对应 [GitCode #133](https://gitcode.com/openJiuwen/agent-protocol/issues/133)。在 7717c59 上，向 `POST /api/datasets` 传入 `min_ttl=500`、`max_ttl=100` 的内联租约时，接口返回 400。创建逻辑已写入数据集目录和配置，交换两个值后用原名重试仍返回 400，提示数据集已存在。

将范围检查提取为 `validate_lease_bounds`。创建路由在鉴权后、创建目录前检查内联配置，`RegistryStore.write_lease_config` 写入时仍执行相同检查。此改动只处理租约参数越界，不清理已有目录，也不改变磁盘写入失败时的处理。

在 Windows、Python 3.13.15 下运行 `python -m pytest -q tests/heartbeat/test_inline_lease_config.py`，9 项通过。新增的三组回归输入覆盖最小 TTL 为零、最大 TTL 小于最小 TTL 和宽限期为负。修复前均在目录应不存在的断言失败，修复后均返回 400 且未留下目录，修正后同名重试返回 200。
