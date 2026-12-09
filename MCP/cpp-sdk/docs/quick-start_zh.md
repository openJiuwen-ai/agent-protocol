# MCP C++ SDK 快速开始

> 目标：构建 MCP C++ SDK，运行服务端示例与工具客户端示例，完成一次 `ListTools` → `CallTool` 往返。
>
> English: [quick-start.md](quick-start.md)

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| 操作系统 | Linux（主要验证平台）/ macOS |
| 编译器 | C++17 及以上 |
| CMake | ≥ 3.15 |
| 系统依赖 | OpenSSL ≥ 1.1.1、libcurl、libevent ≥ 2.1.12、nlohmann_json ≥ 3.11.2（三方库缺失时由 CMake 自动拉取） |

系统依赖安装（按发行版选择其一）：

```bash
# Ubuntu / Debian
sudo apt install build-essential cmake libssl-dev libcurl4-openssl-dev libevent-dev nlohmann-json3-dev
# RHEL / CentOS / Fedora / EulerOS
sudo yum install gcc-c++ cmake openssl-devel libcurl-devel libevent-devel
# macOS
brew install cmake openssl curl libevent nlohmann-json
```

仓库另提供一键脚本 `bash scripts/install_deps.sh`（仅安装 OpenSSL 与 libcurl 开发包，不含编译器与 CMake）。

## 2. 构建 SDK

```bash
cd MCP/cpp-sdk
bash scripts/build.sh
```

默认 Release 构建，产出 `output/lib/libmcp.so`。常用变体：

```bash
bash scripts/build.sh -t Debug --with-tests   # 带单元测试（MCP_ENABLE_TESTS=ON）
bash scripts/build.sh --coverage               # 覆盖率构建（隐含 --with-tests）
bash scripts/build.sh -i                       # 安装（需要 sudo）
```

裁剪开关：`--no-client` / `--no-server` / `--no-http` / `--asan` / `-s`（stdio 单测）。

## 3. 运行示例

`scripts/run_example.sh` 会自动构建并依次运行全部示例（含服务端自动启动）：

```bash
bash scripts/run_example.sh          # 默认服务端端点 http://127.0.0.1:8000/mcp
bash scripts/run_example.sh -p 9000  # 指定端口
```

| 示例 | 演示内容 |
| --- | --- |
| `example/server_example` | Streamable HTTP 服务端：echo / async_echo / progress 工具、Prompt、Resource、Resource Template、Completion，可选 `--auth` Bearer 鉴权、`--stateless`、`--isJsonResponseDisable` |
| `example/client_example/tool_example` | Initialize、SendPing、ListTools（分页）、CallTool、Complete、Progress |
| `example/client_example/prompt_example` | ListPrompts、GetPrompt |
| `example/client_example/resource_example` | ListResources、ReadResource、SubscribeResource |
| `example/client_example/sampling_example` | 服务端发起的 Sampling（`SetSamplingCreateMessageCallback`） |
| `example/python_mcp_client.py` / `python_mcp_server.py` | 与官方 Python MCP SDK 的跨语言互通验证 |

工具客户端示例会打印服务端注册的工具列表并调用 echo 工具回显，即完成「客户端 → 服务端 → 工具执行 → 返回」闭环。

## 4. 运行测试

```bash
bash scripts/build.sh -t Debug --with-tests
cd build && ctest --output-on-failure
```

注意：集成测试使用固定端口（如 8001），需串行执行（`ctest -j1`，或 `ctest -R mcp_client_tests --output-on-failure -j1`）。覆盖率报告用 `bash scripts/run_ut.sh`（gcovr，HTML 输出到 `test_output/`）。

## 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| `nlohmann_json` 等三方库缺失 | 构建时经 `third_party/third_party.cmake` 自动 FetchContent，需网络；或先装系统包 |
| stdio 模式日志污染协议通道 | stdio 传输下必须用 `SetLogCallback` 把日志重定向到文件，勿写 stdout |
| 集成测试偶发端口冲突 | 固定端口导致，按上文串行执行 |

## 下一步

- API 文档总览：[docs/api/README.md](api/README.md)（客户端 / 服务端 / 协议映射）
- 依赖与版本细节：[docs/dependencies.md](dependencies.md)
- 日志 / 错误处理：[docs/logging.md](logging.md)、[docs/errors.md](errors.md)
- 组件选型：[如何选择组件](../../../docs/zh/how-to/choose-a-component.md)

---

## 返回导航

- [返回文档首页](../../../docs/README.md)
- [构建与测试指南](../../../docs/zh/how-to/build-and-test.md)
- [生态架构说明](../../../docs/zh/explanation/architecture.md)
