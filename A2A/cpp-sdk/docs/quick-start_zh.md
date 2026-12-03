# A2A C++ SDK 快速开始

> 目标：构建 A2A C++ SDK（含示例），运行 Hello World 服务端与客户端完成一次消息往返，再体验流式通信示例。
>
> English: [quick-start.md](quick-start.md)

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| 操作系统 | Linux（glibc 或 musl，主要验证平台）/ macOS |
| 编译器 | C++17 及以上（GCC ≥ 9 / Clang ≥ 10） |
| CMake | ≥ 3.15 |
| 系统依赖 | OpenSSL ≥ 1.1.1、libcurl、libevent ≥ 2.1.12、nlohmann_json ≥ 3.11.2 |
| 脚本环境 | 所有 `scripts/*.sh` 必须用 **bash** 执行（`sh` / dash 会因 `set -o pipefail` 失败）；macOS 另需 GNU coreutils（`gtimeout`） |

系统依赖安装：

```bash
# Ubuntu / Debian
sudo apt install build-essential cmake libssl-dev libcurl4-openssl-dev libevent-dev nlohmann-json3-dev
# RHEL / CentOS / Fedora
sudo yum install gcc-c++ cmake openssl-devel libcurl-devel libevent-devel
# macOS
brew install cmake pkgconf openssl@3 curl libevent nlohmann-json coreutils
```

## 2. 构建 SDK 与示例

```bash
cd A2A/cpp-sdk
bash scripts/install_deps.sh   # 安装系统依赖（可选；仅安装系统包时需提权）
bash scripts/build.sh -e           # -e 连带构建示例，产物：output/lib/liba2a.so、output/bin/*
```

常用变体：

```bash
bash scripts/build.sh              # 仅核心库
bash scripts/build.sh -u -t Debug  # 带单元测试
```

## 3. 运行 Hello World 示例

一键冒烟（推荐首次验证）：脚本先后台拉起 Server，再依次运行 helloworld / streaming 的 Client 检查，最后停止 Server：

```bash
bash scripts/run_example.sh
```

默认示例端口 `8888`，JSON-RPC 端点为 `http://127.0.0.1:8888/jsonrpc`；指定端口用环境变量：

```bash
A2A_EXAMPLE_PORT=9000 bash scripts/run_example.sh
```

双终端方式（Server 常驻，便于反复调试 Client）：

```bash
export LD_LIBRARY_PATH="$(pwd)/output/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# 终端 A：前台运行 Server（Ctrl+C 停止）
./output/bin/helloworld_server -i 127.0.0.1 -p 8888

# 终端 B：Server 监听后再运行 Client（发现 Agent Card 后发送消息）
./output/bin/helloworld_client -i 127.0.0.1 -p 8888
```

注意必须先有 Server 再跑 Client，两端 `-i` / `-p` 一致。

## 4. 流式与超时语义示例

```bash
export LD_LIBRARY_PATH="$(pwd)/output/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# 流式：任务状态与产物推送（客户端走 message/stream），同样先 Server 后 Client
./output/bin/streaming_server -i 127.0.0.1 -p 8888
./output/bin/streaming_client -i 127.0.0.1 -p 8888

# 超时语义验证：内置 TCP 桩服务（accept 后不回复），无需真实 Server
./output/bin/timeout_client    # 退出码 = 失败场景数，预期 0
```

## 5. 运行测试

```bash
bash scripts/run_ut.sh                    # 默认含覆盖率与 ASAN
bash scripts/run_ut.sh --no-coverage --no-asan   # 更快；PR 门禁用 --no-coverage
```

也可手动：`bash scripts/build.sh -u -t Debug && cd build && ctest --output-on-failure -V`（需 `LD_LIBRARY_PATH` 指向 `output/lib`）。

## 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 脚本以 `Syntax error` 失败 | 用了 `sh` 执行；必须 `bash scripts/...` |
| 运行示例报找不到 `liba2a.so` | 未设置 `LD_LIBRARY_PATH=$(pwd)/output/lib` |
| 示例连不上 / 端口不对 | 示例默认不监听固定端口，须显式传 `-i` / `-p`，且 Server、Client 保持一致 |
| macOS 下 `run_example.sh` 超时控制异常 | 需要安装 GNU coreutils（`gtimeout`） |
| conda 环境干扰系统库解析 | conda 的 `libcurl` / `openssl` 与系统版本冲突，构建时退出 conda 环境 |

## 下一步

- API 文档总览：[docs/api/README.md](api/README.md)（Agent Card 发现 / 客户端 / 服务端 / 协议映射）
- 错误处理与异常层次：[docs/errors.md](errors.md)
- 依赖说明：[docs/dependencies.md](dependencies.md)
- 组件选型：[如何选择组件](../../../docs/zh/how-to/choose-a-component.md)

---

## 返回导航

- [返回文档首页](../../../docs/README.md)
- [构建与测试指南](../../../docs/zh/how-to/build-and-test.md)
- [生态架构说明](../../../docs/zh/explanation/architecture.md)
