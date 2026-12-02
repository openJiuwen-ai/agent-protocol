---
description: Project instructions for AI coding assistants in MCP.
---

# MCP

Model Context Protocol 的 C++ SDK（项目名 `mcp`，产物 `libmcp.so`），客户端 + 服务端，
Streamable HTTP 与 stdio 传输，含鉴权、Sampling、进度通知与 Roots。项目主体在 `cpp-sdk/`。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- CMake `>=3.15`，C++17；全局 `-Wall -Werror`、`-ftrapv`、stack-protector，警告即错误。
- 依赖：OpenSSL>=1.1.1、libcurl>=8.12、libevent 2.1.12、nlohmann_json 3.11.2、
  http_parser 2.9.4、json-schema-validator 2.3.0；系统包优先，否则 FetchContent。
- 无 clang-format/clang-tidy 配置；编译警告约束是既有规范基线。

## Layout

- `cpp-sdk/include/mcp/`：mcp_client/server/auth/type/error/log 公共头。
- `cpp-sdk/src/{client,server,transport,net,event,auth,shared,log}/`：协议端点、传输、
  socket/buffer、事件循环、鉴权、公共与日志。
- `cpp-sdk/example/`：client/server 示例与 cmake 集成；另附 Python 示例脚本。
- `cpp-sdk/tests/ut/`：GoogleTest（auth/net/http/stdio/st），`MCP_ENABLE_ST_TESTS` 开关控制集成测试；
  `tests/http_client_service/` 辅助服务。

## Commands

- Build: `bash cpp-sdk/scripts/build.sh`
- Unit tests: `bash cpp-sdk/scripts/run_ut.sh`（CTest）
- 仓级入口：`bash ../scripts/run-ut.sh MCP/cpp-sdk`
- 依赖安装：`bash cpp-sdk/scripts/install_deps.sh`

## Boundaries

- 传输（Streamable HTTP / stdio）与鉴权是核心契约；改动核对 `cpp-sdk/docs/api/` 与
  `docs/testing.md` 的测试组织；错误与日志语义见 `docs/errors.md`、`logging.md`。
- `-Werror` 下新增代码必须零警告；不引入未配置的格式化/静态检查工具。
- 不依赖仓内其它项目；公共导出以 `include/mcp/` 头文件为准。

## Docs & Memory

- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `MCP/cpp-sdk/<path>`，
  spec 放 `specs/MCP/`，bugfix 放 `bugfix/MCP/`。