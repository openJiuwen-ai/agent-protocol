---
id: F_20261226_1152_opa_center_relay
title: OPA 组织中心和消息转发站迁移
type: F
author: WeiZheng96
author_email: WeiZheng96@noreply.gitcode.com
created: 2026-12-26
updated: 2026-12-26
modules: [OPA/OPA-center, OPA/OPA-relay]
designs: []
design_note: 迁入两个已有组件，沿用各自的接口与设计，无独立设计提案。
files:
  - OPA/OPA-center/docs/check_contracts.py
  - OPA/OPA-center/tests/relay_v3.py
  - OPA/OPA-center/deploy/test/capacity.py
  - OPA/OPA-center/deploy/test/perf.py
  - OPA/OPA-center/deploy/test/relay_pool.py
  - OPA/OPA-relay/tests/test_contracts.py
---

# OPA 组织中心和消息转发站迁移

[Center](../../../OPA/OPA-center/README.md) 和 [Relay](../../../OPA/OPA-relay/README.md) 独立部署。各模块的 `docs/` 收录设计、接口和样例，模块根目录保留独立发布需要的契约和配置副本。离线检查核对两份内容是否一致。

Center 离线依赖包超过仓库的单文件限制，使用 [Git LFS](../../../OPA/OPA-center/deploy/README.md) 保留原始归档。调整了契约检查、双端联调和压测脚本中的相对路径。接口、权限预设和帧格式沿用原版。压测脚本摘要随路径修改而变化，比较版本时需[在相同条件下重测基线](../../../OPA/OPA-center/deploy/test/README.md#baseline)。

2026-12-26 在 Windows 和 Python 3.11 上执行[离线检查](../../../OPA/README.md#离线检查)，迁移前后均通过 77 组请求响应和 3 份转发帧检查。迁移后 Relay 契约 1 项、客户端 13 项、Center 压测工具单元测试 28 项通过。未执行服务器构建、部署或在线联调。
