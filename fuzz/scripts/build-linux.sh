#!/usr/bin/env bash
# build-linux.sh — Linux 下构建 agent-protocol 解析层 fuzz harness（libFuzzer + ASan）
#                 并可选执行冒烟运行（CI 用）
#
# 用法：
#   bash fuzz/scripts/build-linux.sh                # 仅构建
#   bash fuzz/scripts/build-linux.sh --smoke 60     # 构建后每目标冒烟 60 秒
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
if [ "${1:-}" = "--smoke" ]; then
    SMOKE_SECONDS="${2:-60}"
fi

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
if [ -z "$CLANG_BIN" ]; then
    echo "[toolchain] clang++ not found, trying apt install ..."
    if command -v apt-get >/dev/null 2>&1; then
        APT="apt-get"
        if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1; then APT="sudo apt-get"; fi
        $APT update -qq && $APT install -y -qq clang
        CLANG_BIN="$(command -v clang++)"
    fi
fi
if [ -z "$CLANG_BIN" ]; then
    echo "clang++ not found. Install LLVM or set CLANG_BIN." >&2
    exit 1
fi
echo "[toolchain] $CLANG_BIN ($($CLANG_BIN --version | head -n1))"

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

build_target fuzz_http_parse    harness/fuzz_http_parse.cpp
build_target fuzz_sse_parse     harness/fuzz_sse_parse.cpp
build_target fuzz_jsonrpc_parse harness/fuzz_jsonrpc_parse.cpp

# ---- 冒烟运行（可选） ----
if [ -n "$SMOKE_SECONDS" ]; then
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
