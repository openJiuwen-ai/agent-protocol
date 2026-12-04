#!/usr/bin/env bash
# build-linux.sh — Linux 下构建 agent-protocol 解析层 fuzz harness（libFuzzer + ASan）
#                 并可选执行冒烟运行（CI 用）
#
# 用法：
#   bash fuzz/scripts/build-linux.sh                # 仅构建
#   bash fuzz/scripts/build-linux.sh --smoke 60     # 构建后每目标冒烟 60 秒
#   bash fuzz/scripts/build-linux.sh --smoke-only 60  # 跳过编译，直接冒烟已有产物（CI 分步调用用）
#
# 与 build.ps1（Windows/MSVC-STL）构建同一组 harness，编译参数保持一致；
# Linux/libstdc++ 下 _DISABLE_*_ANNOTATION 宏为无操作，仅用于与 Windows 侧
# 编译参数对齐。Linux 上 ASan/libFuzzer 默认静态链接，无需额外运行库 PATH。

set -euo pipefail

FUZZ_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SDK_ROOT="$FUZZ_ROOT/../A2A/cpp-sdk"
BUILD_DIR="$FUZZ_ROOT/build"
CORPUS_ROOT="$FUZZ_ROOT/corpus"
SEEDS_ROOT="$FUZZ_ROOT/seeds"
ARTIFACTS_DIR="$FUZZ_ROOT/artifacts"

SMOKE_SECONDS=""
BUILD_NEEDED=1
case "${1:-}" in
    --smoke)      SMOKE_SECONDS="${2:-60}" ;;
    --smoke-only) SMOKE_SECONDS="${2:-60}"; BUILD_NEEDED=0 ;;
esac

# ---- third_party：确保 nlohmann/json.hpp 就位（与 build.ps1 同版本） ----
NLOHMANN_DIR="$FUZZ_ROOT/third_party/nlohmann"
NLOHMANN_HEADER="$NLOHMANN_DIR/json.hpp"
if [ ! -s "$NLOHMANN_HEADER" ]; then
    mkdir -p "$NLOHMANN_DIR"
    echo "[deps] downloading nlohmann/json.hpp (v3.11.2) ..."
    curl -sL --max-time 120 -o "$NLOHMANN_HEADER" \
        "https://raw.githubusercontent.com/nlohmann/json/v3.11.2/single_include/nlohmann/json.hpp"
    if [ "$(wc -c < "$NLOHMANN_HEADER")" -lt 100000 ]; then
        echo "json.hpp download failed" >&2
        exit 1
    fi
fi

# ---- clang++：优先环境变量/PATH，缺失时尝试 apt 安装（CI runner 常见场景） ----
CLANG_BIN="${CLANG_BIN:-$(command -v clang++ || true)}"
if [ -z "$CLANG_BIN" ] && [ "$BUILD_NEEDED" -eq 0 ]; then
    # --smoke-only 不做编译，clang++ 缺失不影响运行已有产物
    :
elif [ -z "$CLANG_BIN" ]; then
    echo "[toolchain] clang++ not found, trying apt install ..."
    if command -v apt-get >/dev/null 2>&1; then
        # 非交互前端：极简镜像下 tzdata 等依赖的 debconf 提示会卡死无头 CI
        if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1; then
            sudo env DEBIAN_FRONTEND=noninteractive apt-get update -qq
            sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq clang
        else
            DEBIAN_FRONTEND=noninteractive apt-get update -qq
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq clang
        fi
        CLANG_BIN="$(command -v clang++)"
    fi
fi
if [ -z "$CLANG_BIN" ] && [ "$BUILD_NEEDED" -eq 1 ]; then
    echo "clang++ not found. Install LLVM or set CLANG_BIN." >&2
    exit 1
fi
if [ -n "$CLANG_BIN" ]; then
    echo "[toolchain] $CLANG_BIN ($($CLANG_BIN --version | head -n1))"
fi

# ---- 目标定义：name|源文件... （源文件相对 fuzz 根） ----
# include 路径统一：SDK include/ + src/shared/；jsonrpc 目标另需 third_party/
COMMON_INCS=("-I$SDK_ROOT/include" "-I$SDK_ROOT/src/shared")
CXXFLAGS=(-std=c++17 -O1 -g -fsanitize=fuzzer,address
          -D_DISABLE_STRING_ANNOTATION -D_DISABLE_VECTOR_ANNOTATION
          -fno-omit-frame-pointer)

mkdir -p "$BUILD_DIR"

build_target() {
    local name="$1"; shift
    local -a extra_incs=()
    if [ "$name" = "fuzz_jsonrpc_parse" ]; then
        extra_incs=("-I$FUZZ_ROOT/third_party")
    fi
    local -a sources=()
    local src
    for src in "$@"; do
        sources+=("$FUZZ_ROOT/$src")
    done
    # fuzz_http_parse / fuzz_sse_parse 与 SDK 的 http_common.cpp 一同编译
    if [ "$name" != "fuzz_jsonrpc_parse" ]; then
        sources+=("$SDK_ROOT/src/shared/http_common.cpp")
    fi
    echo "[build] $name"
    "$CLANG_BIN" "${CXXFLAGS[@]}" "${COMMON_INCS[@]}" "${extra_incs[@]}" \
        "${sources[@]}" -o "$BUILD_DIR/$name"
    echo "[ok] $BUILD_DIR/$name"
}

if [ "$BUILD_NEEDED" -eq 1 ]; then
    build_target fuzz_http_parse    harness/fuzz_http_parse.cpp
    build_target fuzz_sse_parse     harness/fuzz_sse_parse.cpp
    build_target fuzz_jsonrpc_parse harness/fuzz_jsonrpc_parse.cpp
fi

# ---- 冒烟运行（可选） ----
if [ -n "$SMOKE_SECONDS" ]; then
    # smoke-only 模式：产物缺失直接失败，而非静默跳过
    for name in fuzz_http_parse fuzz_sse_parse fuzz_jsonrpc_parse; do
        if [ ! -x "$BUILD_DIR/$name" ]; then
            echo "[fail] $BUILD_DIR/$name not found; run build-linux.sh (without --smoke-only) first" >&2
            exit 1
        fi
    done
    mkdir -p "$ARTIFACTS_DIR"
    FAILED=0
    for name in fuzz_http_parse fuzz_sse_parse fuzz_jsonrpc_parse; do
        CORPUS_DIR="$CORPUS_ROOT/$name"
        mkdir -p "$CORPUS_DIR"
        echo ""
        echo "[run] $name for ${SMOKE_SECONDS}s (corpus: $CORPUS_DIR)"
        set +e
        "$BUILD_DIR/$name" "$CORPUS_DIR" \
            -max_total_time="$SMOKE_SECONDS" \
            -rss_limit_mb=2048 -timeout=10 \
            -artifact_prefix="$ARTIFACTS_DIR/crash-$name-" \
            -print_final_stats=1 \
            "$SEEDS_ROOT/$name"
        RC=$?
        set -e
        if [ $RC -ne 0 ]; then
            echo "[FAIL] $name exited with $RC; check crash artifacts under $ARTIFACTS_DIR"
            FAILED=1
        else
            echo "[PASS] $name finished without crashes"
        fi
    done
    if [ $FAILED -ne 0 ]; then
        echo "fuzz smoke found findings" >&2
        exit 1
    fi
    echo ""
    echo "All fuzz smoke targets passed."
fi
