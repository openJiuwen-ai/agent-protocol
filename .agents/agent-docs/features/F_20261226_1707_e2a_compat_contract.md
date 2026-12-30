---
id: F_20261226_1707_e2a_compat_contract
title: E2A 协议兼容矩阵、golden fixtures 与 envelope 契约校验
type: F
author: xieyuantao7
author_email: 15822429601@163.com
modules: [e2a-python-sdk]
files:
  - e2a-python-sdk/e2a/contracts.py
  - e2a-python-sdk/e2a/__init__.py
  - e2a-python-sdk/tests/test_contract_compat.py
  - e2a-python-sdk/tests/fixtures/envelope_request.json
  - e2a-python-sdk/tests/fixtures/response_stream.json
  - e2a-python-sdk/tests/fixtures/acp_session_prompt.json
  - e2a-python-sdk/tests/fixtures/a2a_send_message.json
  - e2a-python-sdk/README.md
designs: []
design_note: 无独立设计；仅新增零依赖的兼容契约校验模块和测试 fixtures，不改变既有 from_dict/line codec 宽松兼容行为。
---

# E2A 协议兼容矩阵、golden fixtures 与 envelope 契约校验

## 关联依据

- 需求：issue #170（第二批优化建议“兼容性与契约测试”）。
- 既有实现：`e2a/models.py`、`e2a/constants.py`、`e2a/adapters.py`、`e2a/wire_codec.py`。
- 日期：2026-12-26。

## 实际实现与决策

- 新增纯标准库模块 `e2a/contracts.py` 并从 `e2a` 顶层导出：
  - `E2A_SUPPORTED_PROTOCOL_VERSIONS=("1.0",)`、`E2A_PROTOCOL_COMPATIBILITY`、`compatible_e2a_protocol_versions()`、`is_supported_e2a_protocol_version()`；
  - `validate_e2a_envelope_contract(data, require_method=True, max_depth=32, max_bytes=1MiB)`：校验 JSON 对象、protocol_version、request_id、method/ext_method、provenance source_protocol、params 类型、W3C traceparent、JSON 可序列化且无 NaN/Infinity、嵌套深度/字节上限；
  - `validate_e2a_response_contract(data, ...)`：校验 protocol_version、response_kind、status、sequence 非负整数、request_id/response_id 非空（存在时）、大小/深度/有限 JSON。
- 保持现有 `E2AEnvelope.from_dict` / `E2AResponse.from_dict` 宽松解析与旧字段迁移逻辑不变；严格校验为调用方可选入口。
- 新增 4 个 golden fixtures（请求信封、流式响应、ACP session/prompt、A2A send message）与 `test_contract_compat.py` 往返/兼容/拒绝路径测试。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-26 E2A 全量单测（含新增契约测试） | Python 3.12 / 复用 jiuwenswarm venv pytest / 纯标准库 | `PYTHONPATH=. python -m pytest tests -q` | 102 passed | 未运行下游 jiuwenswarm/agent-gateway 集成套件 |

### 可见行为、副作用与证据有效范围

兼容矩阵返回 1.0 支持与未知版本空元组；golden 请求/响应/ACP/A2A fixtures 通过严格校验并可往返；缺少 protocol_version/request_id/method、method=ext 缺 ext_method、未知版本/来源、非法 params/traceparent/NaN、超出深度或大小、非法 response_kind/status/sequence 均明确抛出 ValueError；既有 85 项 E2A 测试保持通过。

## 验证结论

- 已证明范围：版本矩阵、golden 线格式回归、envelope/response 必填和边界校验、既有宽松解析兼容。
- 未覆盖或未通过的承诺：未修改下游仓库消费代码；未新增 wire_codec legacy 编解码新 fixture（已有 test_wire_codec 覆盖）。
- 可支持的交付判断：满足 issue #170 核心验收范围。
