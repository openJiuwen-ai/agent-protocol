# agent-protocol fuzz

协议解析层 libFuzzer 模糊测试。当前覆盖 **A2A cpp-sdk** 三条入站解析路径——直接处理来自网络的对端字节，价值最高。

## 覆盖目标

| Harness | 解析路径 | 源码 |
|---|---|---|
| `fuzz_http_parse` | MCP client HTTP 响应头/体解析（Content-Length 校验、Transfer-Encoding 拒绝；生产调用链 `http_client.cpp` `ParseHttpResponse` → `ParseHeadersAndBody`） | `MCP/cpp-sdk/src/shared/http_common.cpp` · `ParseHeadersAndBody` |
| `fuzz_sse_parse` | SSE 流式事件行解析（event/id/data 累积） | `src/shared/http_common.cpp` · `ParseSseLine` |
| `fuzz_jsonrpc_parse` | JSON-RPC 请求体解析、按 method 分发的 params 反序列化、响应体反序列化 | `src/transport/http_server_transport.cpp` · `src/server/jsonrpc_handler.cpp` · `src/shared/jsonrpc.h` |

崩溃判定：libFuzzer + ASan 捕获内存越界/UAF 即缺陷，样本落盘 `artifacts/crash-<target>-*`，可直接复现。反序列化抛出的 `std::exception` 属正常协议拒绝（服务端 catch 回错），不计为崩溃。

## 基线（2026-12-04，clang 23.1.7 + ASan，每目标 90s，全部 PASS）

| Target | 执行次数 | 覆盖块 | 语料条数 |
|---|---|---|---|
| fuzz_http_parse | 1,561,591 | 241 | 352 |
| fuzz_sse_parse | 1,719,583 | 166 | 327 |
| fuzz_jsonrpc_parse | 1,493,646 | 1,686 | 1,705 |

捕获链路经陷阱 harness（内置必崩越界读）实测：libFuzzer 数秒内定位并落盘崩溃样本，ASan 输出完整堆栈。

## 目录结构

```
fuzz/
├── harness/          # libFuzzer harness（LLVMFuzzerTestOneInput）
├── seeds/            # 手写种子（入库，.gitattributes 禁换行归一化保证字节一致）
├── scripts/          # build.ps1 / build-linux.sh / run_fuzz.ps1
├── targets.txt       # harness 注册表（name|源文件|include 目录，目标清单单一来源）
├── third_party/      # nlohmann/json.hpp（v3.11.2，与 SDK third_party 同版本）
├── build/            # 构建产物（git 忽略）
├── corpus/           # 运行时累积语料（git 忽略）
└── artifacts/        # 崩溃/超时样本（git 忽略）
```

## 使用

Windows（需 LLVM 与 VS 2022 C++ 工具集在位）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build.ps1                    # 构建全部
powershell -ExecutionPolicy Bypass -File scripts\run_fuzz.ps1                 # 全部目标各 300s
powershell -ExecutionPolicy Bypass -File scripts\run_fuzz.ps1 -Target fuzz_jsonrpc_parse -Seconds 3600
.\build\fuzz_jsonrpc_parse.exe .\artifacts\crash-fuzz_jsonrpc_parse-<hash>    # 复现崩溃
```

Linux / CI：

```bash
bash fuzz/scripts/build-linux.sh             # 构建（clang 缺失时自动 apt 安装）
bash fuzz/scripts/build-linux.sh --smoke 60  # 构建 + 3 目标各冒烟 60s，崩溃即退出码 1
```

CI 门禁：仓库根 `.gitcode-ci.yml`（GitCode 新版 CI 语法，非 GitLab 系）。push/PR 自动触发 60s/目标冒烟，崩溃即流水线失败；配合分支保护的"需要 CI 任务通过才可合并"作为 PR 准入。首次推送后需在仓库设置 → CI/CD 手动开启服务。

## 工具链与已知坑

- **clang（默认）**：LLVM for Windows（`winget install LLVM.LLVM`），自带完整 libFuzzer/ASan 运行库，自动探测本机 MSVC 链接环境。
- **msvc（备选）**：`build.ps1 -Toolchain msvc`，走 `cl /fsanitize=address /fsanitize=fuzzer`（两个选项分开写，cl 不接受 `fuzzer,address` 合并写法）。`/fsanitize=fuzzer` 只接入 libFuzzer、不做地址插桩，需显式叠加 ASan 才能检出不立即崩溃的越界读写。要求 VS 2022 安装完整 x64 sanitizer 运行库，缺失时报 `LNK1104: clang_rt.asan_dynamic_runtime_thunk-x86_64.lib`，需修复 VS 安装或改用 clang。
- **动态 ASan 运行库**：Windows 下 harness 启动需要 `clang_rt.asan_dynamic-x86_64.dll`（不支持静态链接）：clang 构建取 `<LLVM>\lib\clang\<ver>\lib\windows`，msvc 构建取 `<VCTools>\bin\Hostx64\x64`（仅 VS 开发者提示符下默认在 PATH）。`run_fuzz.ps1` 按 `build\toolchain.txt` 记录的构建工具链自动把对应目录加入会话 PATH；手动跑 exe 需自行加入。
- **MSVC STL 容器注解 ABI**：clang+ASan 下 STL 头自动启用 `annotate_string/vector` 注解，与预编译 fuzzer 运行库链接期 `/failifmismatch` 冲突。脚本已显式 `-D_DISABLE_STRING_ANNOTATION -D_DISABLE_VECTOR_ANNOTATION` 对齐。
- **中文系统编码**：.ps1 一律 UTF-8 with BOM（PowerShell 5.1 无 BOM 按 GBK 解析，语法错乱）；cl 编译中文注释源码需 `/utf-8`。

## 约定

- harness 不引入网络/线程/IO，只构造内存输入喂给纯解析函数，保证可复现。
- 新增解析型代码：在 `fuzz/targets.txt` 注册一行（目标名、源文件、include 目录），并在 `seeds/<目标名>/` 放置种子文件，即接入本地与 CI 冒烟——`build.ps1`、`build-linux.sh`、`run_fuzz.ps1` 与 CI 均从该文件读取目标清单，无需改动任何脚本。
- 崩溃样本归档前用 `-minimize_crash=1` 最小化，随 issue 一起提交。
