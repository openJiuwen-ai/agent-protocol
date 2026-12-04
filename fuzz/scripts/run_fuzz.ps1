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
# - 退出码非 0 表示发现崩溃/超时/OOM，artifacts 下的样本可直接复现：
#   .\build\<target>.exe <crash 文件路径>

param(
    [string]$Target = "all",
    [int]$Seconds = 300,
    [string]$ExtraArgs = ""
)

$ErrorActionPreference = "Stop"

$fuzzRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$buildDir = Join-Path $fuzzRoot "build"
$corpusRoot = Join-Path $fuzzRoot "corpus"
$artifactsDir = Join-Path $fuzzRoot "artifacts"

$targets = @("fuzz_http_parse", "fuzz_sse_parse", "fuzz_jsonrpc_parse")
if ($Target -ne "all") {
    if ($targets -notcontains $Target) { throw "unknown target '$Target'" }
    $targets = @($Target)
}

New-Item -ItemType Directory -Force -Path $artifactsDir | Out-Null

# 动态 ASan 运行库（clang_rt.asan_dynamic-x86_64.dll）不在系统 PATH，
# 运行前把 clang 运行库目录加进本会话 PATH
$asanRuntimeDir = Get-ChildItem "C:\Program Files\LLVM\lib\clang\*\lib\windows" -ErrorAction SilentlyContinue |
    Where-Object { Test-Path (Join-Path $_.FullName "clang_rt.asan_dynamic-x86_64.dll") } |
    Select-Object -First 1 -ExpandProperty FullName
if ($asanRuntimeDir) {
    $env:Path = "$asanRuntimeDir;$env:Path"
} else {
    Write-Warning "clang ASan runtime dir not found; harness may fail to start (0xC0000135)."
}

$failed = @()
foreach ($name in $targets) {
    $exe = Join-Path $buildDir "$name.exe"
    if (-not (Test-Path $exe)) {
        Write-Warning "[skip] $exe not found, build first (scripts\build.ps1 -Target $name)"
        continue
    }
    $corpusDir = Join-Path $corpusRoot $name
    $seedsDir = Join-Path $fuzzRoot "seeds\$name"
    New-Item -ItemType Directory -Force -Path $corpusDir | Out-Null

    Write-Host "`n[run] $name for ${Seconds}s (corpus: $corpusDir)"
    # seeds 目录作为只读语料传入（第二个位置参数），新增输入只写入 corpus
    $args = @(
        $corpusDir,
        "-max_total_time=$Seconds",
        "-rss_limit_mb=2048",
        "-timeout=10",
        "-artifact_prefix=$artifactsDir\crash-$name-",
        "-print_final_stats=1"
    )
    if (Test-Path $seedsDir) { $args += $seedsDir }
    if ($ExtraArgs -ne "") { $args += $ExtraArgs.Split(" ") }

    & $exe @args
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
