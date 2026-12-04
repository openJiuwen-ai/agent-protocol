# Testing Rules（agent-protocol）

各项目独立测试，入口与分层以项目 AGENTS.md 为准；本文件列跨项目口径。

## 各项目入口

| 项目 | 入口 | 说明 |
|---|---|---|
| A2A | `bash A2A/cpp-sdk/scripts/run_ut.sh` | GoogleTest + gmock，CTest；默认覆盖率 + ASAN |
| MCP | `bash MCP/cpp-sdk/scripts/run_ut.sh` 或仓级 `run-ut.sh MCP/cpp-sdk` | GoogleTest；ST 集成测试由 MCP_ENABLE_ST_TESTS 开关 |
| A4P-python-sdk | 项目 `.venv` 内 `pytest`（pyproject 内嵌配置，pythonpath=src） | tests/{unit,integration,examples} 分层，见 tests/README.md |
| A4P-java-sdk | `bash scripts/ut.sh`（JUnit5 + Surefire + JaCoCo） | 产出 junit.xml/HTML/JaCoCo 报告 |
| A4P-arkts-sdk | hypium（@ohos/hypium），`scripts/build.sh` 生成 on-device test hap | 需外部 HarmonyOS SDK 与 java，缺前提如实说明 |
| AgentRegistry | 项目 `.venv` 内 `pytest tests/` | 按功能域分目录（auth/backend/cluster/register/reserve/e2e 等） |
| intelli_router | 项目 `.venv` 内 `pytest`（asyncio auto） | tests/test_*.py 扁平按模块命名 |
| openjiuwen-e2a | 项目 `.venv` 内 `pytest tests/` | 扁平 test_*.py；dev 依赖 pytest |

仓级 `scripts/run-ut.sh` 覆盖 A4P-java-sdk 与 MCP/cpp-sdk；`scripts/build-sdk.sh` 分发构建。

## AgentRegistry 测试材料

`AgentRegistry/docs/testing/curl_test_cases.md` 提供基于 OpenAPI 的 curl 用例与 sqlite3 落库验证，
接口文档见 `docs/backend_api.md`；开发接口相关改动时参考并同步这些材料。

## 证据口径

- 优先定向运行与改动相关的用例。
- 使用各项目自己的 `.venv` / 构建环境，Python 版本以项目声明为准。
- 记录真实命令、结果与未执行项；依赖真实服务/设备/密钥的验证说明前提，缺前提不写成已通过。
- 跨语言协议改动需三语言分别取证，不以某一语言通过推断其余一致。
- 孤立单测不能证明协议端到端互通或服务可用；按风险补集成/契约层回归。