# 构建与测试指南

本文汇总 agent-protocol 各组件的构建与测试入口：仓库根目录提供统一的 CI 入口脚本，各组件目录内提供各自的构建 / 测试脚本与命令。

## 1. 仓库级 CI 入口（推荐）

在仓库根目录执行：

```bash
bash scripts/build-sdk.sh <project> [project options...]
```

| 项目 | 说明 |
| --- | --- |
| `A4P-java-sdk` | 委托 `A4P-java-sdk/scripts/build.sh build`（可用 `bash scripts/build-sdk.sh A4P-java-sdk build` 传子命令） |
| `A4P-arkts-sdk` | 委托其 `scripts/build.sh`；ArkTS 构建需另行提供 SDK 源与工具链 |
| `MCP/cpp-sdk` | 委托其 `scripts/build.sh` |
| `A2A/cpp-sdk` | 委托其 `scripts/build.sh` |
| `intelli_router` | 委托其 `scripts/build.sh`（构建 wheel） |

```bash
bash scripts/run-ut.sh <project>
```

当前支持 `A4P-java-sdk`（`scripts/ut.sh`，SDK + 示例测试 + JaCoCo）与 `MCP/cpp-sdk`（`scripts/run_ut.sh`）。

两个入口都会把输出记录到仓库根 `scripts/build.log` / `scripts/ut.log`。

## 2. 各组件构建与测试命令

### MCP C++ SDK（`MCP/cpp-sdk`，需 Linux / macOS）

```bash
bash scripts/install_deps.sh            # 可选：安装 OpenSSL / libcurl 开发包
bash scripts/build.sh                   # Release -> output/lib/libmcp.so
bash scripts/build.sh -t Debug --with-tests
cd build && ctest --output-on-failure    # 集成测试用固定端口，必要时 ctest -j1
bash scripts/run_ut.sh                   # 覆盖率 + HTML 报告（test_output/）
sh scripts/run_example.sh               # 构建并运行全部示例
```

### A2A C++ SDK（`A2A/cpp-sdk`，需 Linux / macOS）

```bash
bash scripts/install_deps.sh   # 可选：安装系统依赖；仅安装系统包时需提权（建议先审阅脚本）
bash scripts/build.sh -e                 # 核心库 + 示例 -> output/lib/ 与 output/bin/
bash scripts/run_ut.sh --no-coverage     # PR 门禁命令（默认含覆盖率与 ASAN）
bash scripts/run_example.sh              # 冒烟：后台拉起服务端再运行客户端
```

注意：所有脚本必须用 **bash** 执行（`sh` / dash 会失败）；运行示例前 `export LD_LIBRARY_PATH="$(pwd)/output/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"`（`${VAR:+…}` 形式在变量未设置时不产生结尾空元素，空元素会被动态链接器当作当前目录）。

### A2X Registry（`AgentRegistry`，Python ≥ 3.10）

```bash
pip install -e '.[full]'   # 或精简模式 pip install -e .
a2x-registry               # 启动（默认 127.0.0.1:8000）

# 测试
pip install -e '.[dev]'
python -m pytest
```

### OPA（`OPA`）

在 `OPA/` 下用装有 PyYAML、`jsonschema>=4.18` 和 rfc3339-validator 的 Python 3.11+ 环境离线核对契约与样例。

```bash
python -B -X utf8 OPA-center/docs/check_contracts.py
python -B OPA-relay/tests/test_contracts.py
python -m pytest -q OPA-client/worker/tests/test_skill_sources.py OPA-client/tests/test_dependencies.py
```

[组织中心的构建和 Rust 测试](../../../OPA/OPA-center/deploy/README.md)仅在服务器执行。[消息转发站](../../../OPA/OPA-relay/README.md)使用 Nginx 与 Nchan 独立部署。

最后一条命令需要 pytest，检查客户端 Skill 和包边界。完整测试需要分别准备宿主与服务依赖，见 [Client 回归测试](../../../OPA/OPA-client/README.md#依赖与回归测试)。

### A4P Python SDK（`A4P-python-sdk`，Python ≥ 3.10 + uv）

```bash
uv sync
uv run python -m pytest -q
```

覆盖率：`uv run --with pytest-cov python -m pytest --cov=a4p --cov-branch -q`。

### A4P Java SDK（`A4P-java-sdk`，JDK ≥ 17，Maven ≥ 3.9）

```bash
mvn test && mvn package           # Maven 原生
bash scripts/build.sh ut          # SDK + 示例测试，报告输出到 outputs/
```

另提供 Docker 构建环境（官方 Maven 镜像）：`docker build -t a4p-java-build:17 A4P-java-sdk/docker`。

### A4P ArkTS SDK（`A4P-arkts-sdk`，DevEco Studio 5.0+ / API 12）

```bash
bash scripts/build.sh [--ohpm <path>] [--hvigorw <path>]
# 产物：a4p/build/default/outputs/default/a4p.har
#       a4p/build/default/outputs/ohosTest/a4p-ohosTest-unsigned.hap
```

端侧 hypium 测试（300+ 用例）在 DevEco Studio 中对 `a4p/src/ohosTest` 运行；命令行产物为未签名 HAP，安装到真机 / 模拟器前需先签名（如经 DevEco Studio 自动签名）。

### IntelliRouter（`intelli_router`，Python ≥ 3.9）

```bash
pip install -e ".[test]"
python3 -m pytest tests/ -v
bash scripts/build.sh    # 构建 wheel（uv build，回退 python -m build）
```

### openjiuwen-e2a（`openjiuwen-e2a`，Python ≥ 3.11）

```bash
uv sync --group dev
uv run python -m pytest -q
```

## 3. 注意事项

- **平台差异**：两个 C++ SDK 的主要验证平台是 Linux，macOS 次之；ArkTS 构建依赖 HarmonyOS 工具链，Docker 替代见 `A4P-arkts-sdk/docker/`。
- **脚本解释器**：`A2A/cpp-sdk` 的脚本对 `set -o pipefail` 敏感，一律用 bash；MCP 的 `run_example.sh` 为 POSIX sh。
- **固定端口**：MCP 集成测试使用 8001 等固定端口，并行会冲突，按说明串行执行。
- **构建隔离**：各组件独立构建安装，互不依赖；跨仓库依赖（如 agent-gateway 消费 `openjiuwen-e2a`）通过 git 子目录 + commit 钉住。

---

## 返回导航

- [返回文档首页](../../README.md)
- [组件清单参考](../reference/component-matrix.md)
- [快速开始（MCP C++ SDK）](../../../MCP/cpp-sdk/docs/quick-start_zh.md)（各组件快速开始位于其 docs 目录，见文档首页索引）
