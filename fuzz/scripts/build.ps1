# build.ps1 — 构建 agent-protocol 解析层 fuzz harness（libFuzzer + ASan）
#
# 用法（PowerShell）：
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1                 # 构建全部（默认 clang）
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1 -Target fuzz_http_parse
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1 -Toolchain msvc # 走 MSVC /fsanitize=address /fsanitize=fuzzer
#
# 工具链说明：
# - clang（默认）：LLVM 官方 Windows 版自带完整 libFuzzer/ASan 运行库，
#   自动探测已安装的 MSVC 链接环境。推荐。
# - msvc：cl /fsanitize=address /fsanitize=fuzzer（两个选项分开写；cl 不接受
#   逗号合并形式 /fsanitize=fuzzer,address，会按未知选项忽略并报 LNK1561）。
#   /fsanitize=fuzzer 只接入 libFuzzer，不做地址插桩，必须显式叠加
#   /fsanitize=address 才能检出不立即崩溃的越界读写。要求 VS 2022 安装了完整的
#   x64 sanitizer 运行库（clang_rt.asan_dynamic_runtime_thunk-x86_64.lib 等）；若缺失
#   会报 LNK1104，需修复 VS 安装或改用 clang。

param(
    [string]$Target = "all",
    [ValidateSet("clang", "msvc")]
    [string]$Toolchain = "clang",
    [string]$ClangPath = ""
)

$ErrorActionPreference = "Stop"

$fuzzRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$buildDir = Join-Path $fuzzRoot "build"

# ---- third_party：nlohmann/json.hpp 由 git 跟踪（v3.11.2），不再自动下载 ----
# 缺失说明工作区被破坏，明确报错引导恢复；避免静默下载引入版本漂移或残留损坏文件，
# 与 build-linux.sh 的存在性校验口径一致
$nlohmannHeader = Join-Path $fuzzRoot "third_party\nlohmann\json.hpp"
if (-not (Test-Path $nlohmannHeader -PathType Leaf)) {
    throw "$nlohmannHeader not found; it is tracked by git, restore with: " +
          "git checkout -- fuzz/third_party/nlohmann/json.hpp"
}

# ---- 目标清单：单一来源 fuzz/targets.txt（name|源文件|include 目录）----
# 路径为仓库根相对路径；新增 harness 在该文件注册一行 + 补种子即接入构建与冒烟。
# 任何构建动作前完成清单合法性校验：3 个 '|' 分隔字段、name 非空且唯一、
# 源文件与 include 目录必须存在；出错输出 targets.txt:<行号>: <原因> 并终止
$repoRoot = (Resolve-Path (Join-Path $fuzzRoot "..")).Path
$targets = [ordered]@{}
$manifestLines = Get-Content (Join-Path $fuzzRoot "targets.txt")
for ($i = 0; $i -lt $manifestLines.Count; $i++) {
    $line = $manifestLines[$i].Trim()
    if ($line -eq "" -or $line.StartsWith("#")) { continue }
    $lineno = $i + 1
    $fields = $line.Split("|")
    if ($fields.Count -ne 3) {
        throw "targets.txt:${lineno}: expected 3 fields (name|sources|includes), found $($fields.Count)"
    }
    $name = $fields[0].Trim()
    if ($name -eq "") {
        throw "targets.txt:${lineno}: target name is empty"
    }
    if ($targets.Contains($name)) {
        throw "targets.txt:${lineno}: duplicate target name '$name'"
    }
    $srcsCsv = $fields[1].Trim()
    if ($srcsCsv -eq "") {
        throw "targets.txt:${lineno}: sources field is empty (target '$name')"
    }
    $incsCsv = $fields[2].Trim()
    if ($incsCsv -eq "") {
        throw "targets.txt:${lineno}: includes field is empty (target '$name')"
    }
    foreach ($s in $srcsCsv.Split(",")) {
        $s = $s.Trim()
        if (-not (Test-Path (Join-Path $repoRoot $s) -PathType Leaf)) {
            throw "targets.txt:${lineno}: source not found: $s (target '$name')"
        }
    }
    foreach ($inc in $incsCsv.Split(",")) {
        $inc = $inc.Trim()
        if (-not (Test-Path (Join-Path $repoRoot $inc) -PathType Container)) {
            throw "targets.txt:${lineno}: include dir not found: $inc (target '$name')"
        }
    }
    $targets[$name] = @{
        sources  = @($srcsCsv.Split(",") | ForEach-Object { Join-Path $repoRoot $_.Trim() })
        includes = @($incsCsv.Split(",") | ForEach-Object { Join-Path $repoRoot $_.Trim() })
    }
}
if ($targets.Count -eq 0) {
    throw "targets.txt: no targets found (empty or comment-only manifest)"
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
    # 便携版目录名版本号通配（LLVM-*），与 run_fuzz.ps1 口径一致
    $portableClang = Get-Item (Join-Path $env:USERPROFILE "llvm-portable\LLVM-*\bin\clang++.exe") `
        -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
    $clangCandidates = @($ClangPath, $env:CLANG_PP,
        "C:\Program Files\LLVM\bin\clang++.exe", $portableClang) | Where-Object { $_ }
    $clang = $clangCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $clang) {
        throw "clang++ not found. Install LLVM (winget install LLVM.LLVM), place any-version " +
              "portable clang at %USERPROFILE%\llvm-portable\LLVM-*\bin\clang++.exe, or pass -ClangPath."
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
        # /fsanitize=fuzzer 只接入 libFuzzer（覆盖率 + 驱动），不含地址插桩，
        # 必须显式叠加 /fsanitize=address 才能检出不立即崩溃的越界读写；
        # cl 不接受 /fsanitize=fuzzer,address 合并写法（D9002 按未知选项忽略）。
        # ASan 需要调试信息才能输出符号化堆栈，/Zi 与 clang 路径的 -g 对齐；
        # PDB 落在 build 目录，与 clang 路径的 <name>.pdb 位置一致
        $outPdb = [System.IO.Path]::ChangeExtension($outExe, ".pdb")
        $clArgs = "/nologo /std:c++17 /EHsc /MD /O2 /Zi /W3 /utf-8 $incArgs /fsanitize=address /fsanitize=fuzzer $srcArgs /Fe:`"$outExe`" /Fd:`"$outPdb`" /link /INCREMENTAL:NO"
        # 在 build 目录下调用 cl：源文件与 include 均为绝对路径，默认落在当前目录的
        # .obj 随之进入 build（已被忽略），避免污染源码树
        Push-Location $buildDir
        try {
            cmd /c "call `"$vsdevcmd`" -arch=x64 -no_logo && cl $clArgs"
            if ($LASTEXITCODE -ne 0) { throw "build failed for $name (cl exit $LASTEXITCODE)" }
        } finally {
            Pop-Location
        }
    }
}

foreach ($name in $selected.Keys) {
    $t = $selected[$name]
    $outExe = Join-Path $buildDir "$name.exe"
    Write-Host "[build] $name ($Toolchain)"
    & $invoke $name $t $outExe
    Write-Host "[ok] $outExe"
}

# 记录本次构建所用工具链：两种工具链的产物都依赖 clang_rt.asan_dynamic-x86_64.dll，
# 但 DLL 分别随 LLVM 与 VS 分发；run_fuzz.ps1 据此选择对应的运行库目录加入 PATH
Set-Content -Path (Join-Path $buildDir "toolchain.txt") -Value $Toolchain

Write-Host "`nAll builds finished. Run with scripts\run_fuzz.ps1"
