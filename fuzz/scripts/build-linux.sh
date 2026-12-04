#!/usr/bin/env bash
# build-linux.sh — Linux 下构建 agent-protocol 解析层 fuzz harness（libFuzzer + ASan）
#                 并可选执行冒烟运行（CI 用）
#
# 用法：
#   bash fuzz/scripts/build-linux.sh                # 仅构建
#   bash fuzz/scripts/build-linux.sh --smoke 60     # 构建后每目标冒烟 60 秒
#
# 目标清单单一来源为 fuzz/targets.txt（name|源文件|include 目录，仓库根相对路径）；
# 新增 harness 注册一行 + 补种子文件即接入构建与冒烟，build.ps1 / run_fuzz.ps1 读取同一清单。
#
# 与 build.ps1（Windows/MSVC-STL）构建同一组 harness，编译参数保持一致；
# Linux/libstdc++ 下 _DISABLE_*_ANNOTATION 宏为无操作，仅用于与 Windows 侧
# 编译参数对齐。Linux 上 ASan/libFuzzer 默认静态链接，无需额外运行库 PATH。

set -euo pipefail

FUZZ_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_ROOT="$(cd "$FUZZ_ROOT/.." && pwd)"
BUILD_DIR="$FUZZ_ROOT/build"
CORPUS_ROOT="$FUZZ_ROOT/corpus"
SEEDS_ROOT="$FUZZ_ROOT/seeds"
ARTIFACTS_DIR="$FUZZ_ROOT/artifacts"
MANIFEST="$FUZZ_ROOT/targets.txt"

usage() {
    echo "usage: bash fuzz/scripts/build-linux.sh [--smoke <seconds>]" >&2
    echo "  --smoke <seconds>  build, then fuzz-smoke each target for <seconds>" >&2
}

SMOKE_SECONDS=""
case "${1:-}" in
    "")
        ;;  # 无参数：仅构建
    --smoke)
        if [ $# -ne 2 ]; then
            echo "error: --smoke requires exactly one argument (seconds)" >&2
            usage
            exit 2
        fi
        if ! [[ "$2" =~ ^[1-9][0-9]*$ ]]; then
            echo "error: --smoke seconds must be a positive integer, got '$2'" >&2
            usage
            exit 2
        fi
        SMOKE_SECONDS="$2" ;;
    *)
        echo "error: unknown argument '$1'" >&2
        usage
        exit 2 ;;
esac

# ---- 目标清单：解析 + 合法性校验（任何构建动作前完成，出错即退）----
# 规则：每行 3 个 '|' 分隔字段（name|源文件csv|include 目录csv，忽略注释与空行），
# name 非空、不含空白、唯一，源文件与 include 目录必须存在；
# 校验失败输出 targets.txt:<行号>: <原因>，退出码 1
TARGET_TABLE=""
TARGET_NAMES=""
declare -A _SEEN_NAME=()
_lineno=0
while IFS= read -r _raw || [ -n "$_raw" ]; do
    _lineno=$((_lineno + 1))
    _line="${_raw%$'\r'}"
    _line="${_line#"${_line%%[![:space:]]*}"}"   # 去首空白
    _line="${_line%"${_line##*[![:space:]]}"}"   # 去尾空白
    if [ -z "$_line" ] || [ "${_line:0:1}" = "#" ]; then
        continue
    fi
    IFS='|' read -r _name _srcs _incs _extra <<< "$_line"
    if [ -n "${_extra:-}" ]; then
        echo "targets.txt:$_lineno: expected 3 fields (name|sources|includes), got extra field" >&2
        exit 1
    fi
    if [ -z "$_name" ]; then
        echo "targets.txt:$_lineno: target name is empty" >&2
        exit 1
    fi
    if [[ ! "$_name" =~ ^[A-Za-z0-9._-]+$ ]]; then
        echo "targets.txt:$_lineno: invalid target name '$_name' (allowed: letters, digits, . _ -)" >&2
        exit 1
    fi
    if [ -n "${_SEEN_NAME[$_name]:-}" ]; then
        echo "targets.txt:$_lineno: duplicate target name '$_name'" >&2
        exit 1
    fi
    _SEEN_NAME[$_name]=1
    if [ -z "$_srcs" ]; then
        echo "targets.txt:$_lineno: sources field is empty (target '$_name')" >&2
        exit 1
    fi
    if [ -z "$_incs" ]; then
        echo "targets.txt:$_lineno: includes field is empty (target '$_name')" >&2
        exit 1
    fi
    for _p in ${_srcs//,/ }; do
        if [ ! -f "$REPO_ROOT/$_p" ]; then
            echo "targets.txt:$_lineno: source not found: $_p (target '$_name')" >&2
            exit 1
        fi
    done
    for _p in ${_incs//,/ }; do
        if [ ! -d "$REPO_ROOT/$_p" ]; then
            echo "targets.txt:$_lineno: include dir not found: $_p (target '$_name')" >&2
            exit 1
        fi
    done
    TARGET_TABLE+="${_line}"$'\n'
    TARGET_NAMES+="$_name"$'\n'
done < "$MANIFEST"
if [ -z "$TARGET_NAMES" ]; then
    echo "targets.txt: no targets found (empty or comment-only manifest)" >&2
    exit 1
fi

# ---- third_party：nlohmann/json.hpp 由 git 跟踪（v3.11.2），不再自动下载 ----
# 缺失说明工作区被破坏，明确报错引导恢复；避免静默下载引入版本漂移，
# 以及上次失败下载残留的空/截断文件被 [ ! -s ] 之外的情形掩盖
NLOHMANN_HEADER="$FUZZ_ROOT/third_party/nlohmann/json.hpp"
if [ ! -f "$NLOHMANN_HEADER" ]; then
    echo "error: $NLOHMANN_HEADER not found; it is tracked by git, restore with:" >&2
    echo "  git checkout -- fuzz/third_party/nlohmann/json.hpp" >&2
    exit 1
fi

# ---- clang++：优先环境变量/PATH，缺失时尝试 apt 安装（CI runner 常见场景） ----
CLANG_BIN="${CLANG_BIN:-$(command -v clang++ || true)}"
if [ -z "$CLANG_BIN" ]; then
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
        # 追加 || true：安装失败/clang++ 仍缺失时命令替换不能触发 set -e 退出，
        # 交由下方统一错误分支给出友好提示
        CLANG_BIN="$(command -v clang++ || true)"
    fi
fi
if [ -z "$CLANG_BIN" ]; then
    echo "clang++ not found. Install LLVM or set CLANG_BIN." >&2
    exit 1
fi
echo "[toolchain] $CLANG_BIN ($($CLANG_BIN --version | head -n1))"

# ---- 编译参数 ----
CXXFLAGS=(-std=c++17 -O1 -g -fsanitize=fuzzer,address
          -D_DISABLE_STRING_ANNOTATION -D_DISABLE_VECTOR_ANNOTATION
          -fno-omit-frame-pointer)

mkdir -p "$BUILD_DIR"

# 逗号分隔字段展开为绝对路径数组（IFS 置为逗号做分词；路径本身不含逗号）
build_target() {
    local name="$1" srcs_csv="$2" incs_csv="$3"
    local -a sources=() incs=()
    local p
    local IFS=','
    for p in $srcs_csv; do sources+=("$REPO_ROOT/$p"); done
    for p in $incs_csv; do incs+=("-I$REPO_ROOT/$p"); done
    echo "[build] $name"
    "$CLANG_BIN" "${CXXFLAGS[@]}" "${incs[@]}" "${sources[@]}" -o "$BUILD_DIR/$name"
    echo "[ok] $BUILD_DIR/$name"
}

while IFS='|' read -r name srcs incs; do
    # TARGET_TABLE 以换行结尾、herestring 又补一个换行，会产生末尾空行，跳过
    if [ -z "$name" ]; then
        continue
    fi
    build_target "$name" "$srcs" "$incs"
done <<< "$TARGET_TABLE"

# ---- 冒烟运行（可选） ----
if [ -n "$SMOKE_SECONDS" ]; then
    # 构建在同一调用内已完成，产物缺失说明构建失败（set -e 下不可达，
    # 此处兜底显式失败而非静默跳过）
    for name in $TARGET_NAMES; do
        if [ ! -x "$BUILD_DIR/$name" ]; then
            echo "[fail] $BUILD_DIR/$name not found" >&2
            exit 1
        fi
    done
    mkdir -p "$ARTIFACTS_DIR"
    FAILED=0
    for name in $TARGET_NAMES; do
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
