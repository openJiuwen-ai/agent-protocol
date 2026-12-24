# run_fuzz.ps1 — 运行 fuzz harness（libFuzzer）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\run_fuzz.ps1                          # 全部目标各跑 300 秒
#   powershell -ExecutionPolicy Bypass -File scripts\run_fuzz.ps1 -Target fuzz_http_parse
#   powershell -ExecutionPolicy Bypass -File scripts\run_fuzz.ps1 -Seconds 60             # CI 冒烟
#
# 输出：
# - 语料库与覆盖信息持续累积在 corpus\<target>\
# - 崩溃样本写入 artifacts\crash-<target>-*（libFuzzer 默认命名）
# - 退出码非 0 表示发现崩溃/超时/OOM 或构建产物缺失；artifacts 下的样本可直接复现：
#   .\build\<target>.exe <crash 文件路径>

param(
    [string]$Target = "all",
    [int]$Seconds = 300,
    [string]$ExtraArgs = "",
    [string]$ClangPath = ""
)

$ErrorActionPreference = "Stop"

$fuzzRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$buildDir = Join-Path $fuzzRoot "build"
$corpusRoot = Join-Path $fuzzRoot "corpus"
$artifactsDir = Join-Path $fuzzRoot "artifacts"

# 目标清单单一来源：fuzz/targets.txt（与 build.ps1 / build-linux.sh 共用）
$allTargets = Get-Content (Join-Path $fuzzRoot "targets.txt") | ForEach-Object {
    $line = $_.Trim()
    if ($line -eq "" -or $line.StartsWith("#")) { return }
    $line.Split("|")[0]
}
$targets = @($allTargets)
if ($targets.Count -eq 0) {
    throw "targets.txt: no targets found (empty or comment-only manifest)"
}
if ($Target -ne "all") {
    if ($targets -notcontains $Target) { throw "unknown target '$Target'" }
    $targets = @($Target)
}

New-Item -ItemType Directory -Force -Path $artifactsDir | Out-Null

# 动态 ASan 运行库（clang_rt.asan_dynamic-x86_64.dll）不在系统 PATH，
# 运行前把本次构建所用工具链的运行库目录加进本会话 PATH。
# 工具链以 build\toolchain.txt 为准（build.ps1 每次构建写入），缺失时按 clang 处理
$builtToolchain = "clang"
$toolchainMarker = Join-Path $buildDir "toolchain.txt"
if (Test-Path $toolchainMarker) {
    $builtToolchain = (Get-Content $toolchainMarker -Raw).Trim()
}
$asanRuntimeDir = $null
if ($builtToolchain -eq "msvc") {
    # msvc：harness 依赖 VS 自带运行库，位于 <VCTools>\bin\Hostx64\x64，
    # 仅在 VS 开发者提示符下默认在 PATH；通过 vswhere 定位，与 build.ps1 口径一致
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path $vswhere) {
        $vsPath = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
        if ($vsPath) {
            $vcToolsVerFile = Join-Path $vsPath "VC\Auxiliary\Build\Microsoft.VCToolsVersion.default.txt"
            if (Test-Path $vcToolsVerFile) {
                $vcToolsVer = (Get-Content $vcToolsVerFile -Raw).Trim()
                $msvcRuntimeDir = Join-Path $vsPath "VC\Tools\MSVC\$vcToolsVer\bin\Hostx64\x64"
                if (Test-Path (Join-Path $msvcRuntimeDir "clang_rt.asan_dynamic-x86_64.dll")) {
                    $asanRuntimeDir = $msvcRuntimeDir
                }
            }
        }
    }
} else {
    # clang：LLVM 位置探测顺序与 build.ps1 对齐：-ClangPath > $env:CLANG_PP >
    # 默认安装目录 > %USERPROFILE%\llvm-portable\（便携版，版本号通配）
    $portableClang = Get-Item (Join-Path $env:USERPROFILE "llvm-portable\LLVM-*\bin\clang++.exe") `
        -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
    $clangCandidates = @($ClangPath, $env:CLANG_PP,
        "C:\Program Files\LLVM\bin\clang++.exe", $portableClang) | Where-Object { $_ }
    $clang = $clangCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($clang) {
        $llvmRoot = Split-Path -Parent (Split-Path -Parent $clang)  # clang++ 位于 <LLVM 根>\bin
        $asanRuntimeDir = Get-ChildItem (Join-Path $llvmRoot "lib\clang\*\lib\windows") `
            -ErrorAction SilentlyContinue |
            Where-Object { Test-Path (Join-Path $_.FullName "clang_rt.asan_dynamic-x86_64.dll") } |
            Select-Object -First 1 -ExpandProperty FullName
    }
}
if ($asanRuntimeDir) {
    $env:Path = "$asanRuntimeDir;$env:Path"
} else {
    Write-Warning "$builtToolchain ASan runtime dir not found; harness may fail to start (0xC0000135)."
}

$failed = @()
foreach ($name in $targets) {
    $exe = Join-Path $buildDir "$name.exe"
    if (-not (Test-Path $exe)) {
        # 缺失产物记为失败而非跳过，避免自动化/CI 调用假阳性通过
        Write-Warning "[fail] $exe not found; run scripts\build.ps1 -Target $name first"
        $failed += $name
        continue
    }
    $corpusDir = Join-Path $corpusRoot $name
    $seedsDir = Join-Path $fuzzRoot "seeds\$name"
    New-Item -ItemType Directory -Force -Path $corpusDir | Out-Null

    Write-Host "`n[run] $name for ${Seconds}s (corpus: $corpusDir)"
    # seeds 目录作为只读语料传入（第二个位置参数），新增输入只写入 corpus
    $fuzzArgs = @(
        $corpusDir,
        "-max_total_time=$Seconds",
        "-rss_limit_mb=2048",
        "-timeout=10",
        "-artifact_prefix=$artifactsDir\crash-$name-",
        "-print_final_stats=1"
    )
    if (Test-Path $seedsDir) { $fuzzArgs += $seedsDir }
    if ($ExtraArgs -ne "") { $fuzzArgs += $ExtraArgs.Split(" ") }

    & $exe @fuzzArgs
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        Write-Host "[FAIL] $name exited with $code; check crash artifacts under $artifactsDir"
        $failed += $name
    } else {
        Write-Host "[PASS] $name finished without crashes"
    }
}

if ($failed.Count -gt 0) {
    Write-Error "targets with findings: $($failed -join ', ')"
    exit 1
}
Write-Host "`nAll targets passed."
