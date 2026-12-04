# build.ps1 — 构建 agent-protocol 解析层 fuzz harness（libFuzzer + ASan）
#
# 用法（PowerShell）：
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1                 # 构建全部（默认 clang）
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1 -Target fuzz_http_parse
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1 -Toolchain msvc # 走 MSVC /fsanitize=fuzzer
#
# 工具链说明：
# - clang（默认）：LLVM 官方 Windows 版自带完整 libFuzzer/ASan 运行库，
#   自动探测已安装的 MSVC 链接环境。推荐。
# - msvc：cl /fsanitize=fuzzer。要求 VS 2022 安装了完整的 x64 sanitizer
#   运行库（clang_rt.asan_dynamic_runtime_thunk-x86_64.lib 等）；若缺失
#   会报 LNK1104，需修复 VS 安装或改用 clang。

param(
    [string]$Target = "all",
    [ValidateSet("clang", "msvc")]
    [string]$Toolchain = "clang",
    [string]$ClangPath = ""
)

$ErrorActionPreference = "Stop"

$fuzzRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$sdkRoot = Join-Path $fuzzRoot "..\A2A\cpp-sdk"
$buildDir = Join-Path $fuzzRoot "build"

# ---- third_party：确保 nlohmann/json.hpp 就位 ----
$nlohmannDir = Join-Path $fuzzRoot "third_party\nlohmann"
$nlohmannHeader = Join-Path $nlohmannDir "json.hpp"
if (-not (Test-Path $nlohmannHeader)) {
    New-Item -ItemType Directory -Force -Path $nlohmannDir | Out-Null
    $url = "https://raw.githubusercontent.com/nlohmann/json/v3.11.2/single_include/nlohmann/json.hpp"
    Write-Host "[deps] downloading nlohmann/json.hpp (v3.11.2) ..."
    curl.exe -sL --max-time 120 -o $nlohmannHeader $url
    if ((Get-Item $nlohmannHeader).Length -lt 100000) {
        throw "json.hpp download failed (size $((Get-Item $nlohmannHeader).Length) bytes)"
    }
}

# ---- 目标定义：target -> { sources, includes } ----
$targets = [ordered]@{
    "fuzz_http_parse" = @{
        sources = @(
            (Join-Path $fuzzRoot "harness\fuzz_http_parse.cpp"),
            (Join-Path $sdkRoot "src\shared\http_common.cpp")
        )
        includes = @((Join-Path $sdkRoot "include"), (Join-Path $sdkRoot "src\shared"))
    }
    "fuzz_sse_parse" = @{
        sources = @(
            (Join-Path $fuzzRoot "harness\fuzz_sse_parse.cpp"),
            (Join-Path $sdkRoot "src\shared\http_common.cpp")
        )
        includes = @((Join-Path $sdkRoot "include"), (Join-Path $sdkRoot "src\shared"))
    }
    "fuzz_jsonrpc_parse" = @{
        sources = @((Join-Path $fuzzRoot "harness\fuzz_jsonrpc_parse.cpp"))
        includes = @((Join-Path $sdkRoot "include"), (Join-Path $sdkRoot "src\shared"), (Join-Path $fuzzRoot "third_party"))
    }
}

if ($Target -ne "all") {
    if (-not $targets.Contains($Target)) { throw "unknown target '$Target'" }
    $selected = [ordered]@{ $Target = $targets[$Target] }
} else {
    $selected = $targets
}

New-Item -ItemType Directory -Force -Path $buildDir | Out-Null

# ---- 工具链命令封装 ----
if ($Toolchain -eq "clang") {
    # clang 路径解析顺序：-ClangPath 参数 > 环境变量 > Program Files > 用户目录便携版
    $clangCandidates = @($ClangPath, $env:CLANG_PP,
        "C:\Program Files\LLVM\bin\clang++.exe",
        (Join-Path $env:USERPROFILE "llvm-portable\LLVM-23.1.7-Windows-X64\bin\clang++.exe")) | Where-Object { $_ }
    $clang = $clangCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $clang) {
        throw "clang++ not found. Install LLVM (winget install LLVM.LLVM) or place portable " +
              "clang at %USERPROFILE%\llvm-portable\, or pass -ClangPath."
    }
    Write-Host "[toolchain] $clang"
    $invoke = {
        param($name, $t, $outExe)
        $incTokens = @($t.includes | ForEach-Object { "-I$_" })
        # PowerShell 对含空格的参数自动加引号；-I 与路径同 token 可避免引号问题
        # LLVM 23 + MSVC STL：STL 头自动启用 ASan 容器注解 ABI（annotate_string/vector），
        # 与预编译 fuzzer 运行库（无注解）链接期 /failifmismatch 冲突；
        # 显式关闭 STL 注解以对齐 ABI（ASan 内存检测不受影响）
        & $clang -std=c++17 -O1 -g "-fsanitize=fuzzer,address" "-D_DISABLE_STRING_ANNOTATION" "-D_DISABLE_VECTOR_ANNOTATION" -fno-omit-frame-pointer @incTokens @($t.sources) -o $outExe
        if ($LASTEXITCODE -ne 0) { throw "build failed for $name (clang exit $LASTEXITCODE)" }
    }
} else {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (-not (Test-Path $vswhere)) { throw "vswhere not found; install Visual Studio 2022." }
    $vsPath = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if (-not $vsPath) { throw "VS 2022 with C++ toolset not found." }
    $vsdevcmd = Join-Path $vsPath "Common7\Tools\vsdevcmd.bat"
    if (-not (Test-Path $vsdevcmd)) { throw "vsdevcmd.bat not found under $vsPath" }
    $invoke = {
        param($name, $t, $outExe)
        $srcArgs = ($t.sources | ForEach-Object { "`"$_`"" }) -join " "
        $incArgs = ($t.includes | ForEach-Object { "/I`"$_`"" }) -join " "
        $clArgs = "/nologo /std:c++17 /EHsc /MD /O2 /W3 /utf-8 $incArgs /fsanitize=fuzzer $srcArgs /Fe:`"$outExe`" /link /INCREMENTAL:NO"
        cmd /c "call `"$vsdevcmd`" -arch=x64 -no_logo && cl $clArgs"
        if ($LASTEXITCODE -ne 0) { throw "build failed for $name (cl exit $LASTEXITCODE)" }
    }
}

foreach ($name in $selected.Keys) {
    $t = $selected[$name]
    $outExe = Join-Path $buildDir "$name.exe"
    Write-Host "[build] $name ($Toolchain)"
    & $invoke $name $t $outExe
    Write-Host "[ok] $outExe"
}

Write-Host "`nAll builds finished. Run with scripts\run_fuzz.ps1"
