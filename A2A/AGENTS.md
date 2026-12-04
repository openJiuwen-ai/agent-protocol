---
description: Project instructions for AI coding assistants in A2A.
---

# A2A

Agent2Agent 协议 v1.0 的 C++ SDK（项目名 `a2a_cpp`，产物 `liba2a.so`），客户端 + 服务端，
HTTP + JSON-RPC 传输。项目主体在 `cpp-sdk/`。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- CMake `>=3.15`，C++17（GCC 9+ / Clang 10+）；Linux 主验证，macOS 支持。
- 依赖：OpenSSL>=1.1.1、libcurl 7.x+、libevent 2.1.12、nlohmann_json 3.11.2、http_parser 2.9.4；
  系统包优先，否则 FetchContent 自动拉取（`cpp-sdk/third_party/third_party.cmake`）。
- `.clang-format` 已配置，按其执行；无 clang-tidy。

## Layout

- `cpp-sdk/include/{client,server}/` 与 `types.h`、`error.h`：公共头。
- `cpp-sdk/src/{client,server,transport,event,shared,log,utils}/`：协议端点、HTTP 传输、
  libevent 事件循环、公共类型、日志与工具。
- `cpp-sdk/examples/`：helloworld / streaming / timeout 示例。
- `cpp-sdk/tests/ut/`：GoogleTest + gmock，按模块分子目录。

## Commands

- Build: `bash cpp-sdk/scripts/build.sh`（`-e` 示例 / `-u` 测试 / `-c` 覆盖率 / `--asan`）
- Unit tests: `bash cpp-sdk/scripts/run_ut.sh`（CTest，默认覆盖率 + ASAN）
- 依赖安装：`bash cpp-sdk/scripts/install_deps.sh`

## Boundaries

- 协议 v1.0 契约：客户端 Agent Card 发现、发消息、查询/取消任务、流式事件；
  服务端 AgentExecutor 注册、任务生命周期、拦截器与自定义 TaskStore。
- 协议映射变化核对 `cpp-sdk/docs/api/protocol-mapping.md` 与 client/server API 文档；
  错误与日志语义见 `cpp-sdk/docs/errors.md`、`logging.md`。
- 不依赖仓内其它项目；公共导出以 `include/` 头文件为准。

## Docs & Memory

- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `A2A/cpp-sdk/<path>`，
  spec 放 `specs/A2A/`，bugfix 放 `bugfix/A2A/`。