[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PluginZip,
    [Parameter(Mandatory)][ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$Publisher,
    [Parameter(Mandatory)][ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$ArchiveSha256,
    [string]$GatewayRoot = $env:OPA_GATEWAY_ROOT,
    [string]$NativeRoot = $env:OPA_WORKSWARM_ROOT,
    [string]$GatewaySource = 'https://gitcode.com/openJiuwen/agent-gateway.git',
    [string]$WorkSwarmSource = 'https://gitcode.com/openJiuwen/jiuwenswarm.git',
    [string]$InstanceHome,
    [Parameter(Mandatory)][string]$HostHome,
    [string]$GatewayPython, [string]$WorkerPython,
    [switch]$PersonalWeb, [switch]$ReuseHosts, [switch]$DependenciesOnly, [switch]$SkipTui
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $HostHome).Path
$runtime = Join-Path $root '.test-runtime'
function Invoke-OpaStep {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE) { throw "$Program exited with status $LASTEXITCODE" }
}
function Resolve-OpaPath([string]$Value) {
    return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Value)
}
$zip = (Resolve-Path -LiteralPath $PluginZip).Path
if ((Get-FileHash -LiteralPath $zip).Hash -ne $ArchiveSha256) { throw 'OPA ZIP SHA256 mismatch' }
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::OpenRead($zip)
try {
    $reader = [IO.StreamReader]::new($archive.GetEntry('plugin.yaml').Open())
    try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
} finally { $archive.Dispose() }
$pair = & "$PSScriptRoot/host_pair.ps1"
if ($manifest.id -ne 'opa' -or $manifest.platform -ne 'win_amd64' -or $manifest.python -ne '3.12' -or
    $manifest.gateway -notmatch '^[0-9a-f]{40}$' -or $manifest.jiuwenswarm -ne $pair.jiuwenswarm.commit) {
    throw 'Expected OPA for Windows x64, Python 3.12 and the selected Jiuwenswarm version'
}
if (!$InstanceHome) { $InstanceHome = Join-Path $runtime "zip-$($ArchiveSha256.Substring(0,12))" }
$InstanceHome = Resolve-OpaPath $InstanceHome
if (Test-Path -LiteralPath $InstanceHome) { throw "Already exists: $InstanceHome. Use scripts/use_zip.ps1 or select a new -InstanceHome." }
if (!$GatewayRoot) { $GatewayRoot = Join-Path $runtime "gateway-$($manifest.gateway.Substring(0,9))" }
if (!$NativeRoot) { $NativeRoot = Join-Path $runtime "jiuwenswarm-$($pair.jiuwenswarm.version)" }
$gw = Resolve-OpaPath $GatewayRoot
$sw = Resolve-OpaPath $NativeRoot
function Confirm-OpaCheckout([string]$Path, [string]$Source, [string]$Revision) {
    if (!(Test-Path -LiteralPath $Path)) {
        if ($ReuseHosts) { throw "Missing host checkout: $Path" }
        Invoke-OpaStep git @('clone','--no-checkout','--',$Source,$Path)
        Invoke-OpaStep git @('-C',$Path,'-c','core.longpaths=true','checkout','--detach',$Revision)
    }
    $head = & git -C $Path rev-parse HEAD
    if ($LASTEXITCODE -or $head -ne $Revision) { throw "Wrong checkout at $Path. ZIP requires $Revision" }
    Invoke-OpaStep git @('-C',$Path,'diff','--quiet','HEAD','--')
}
if ($manifest.gateway_patch) { throw 'Use a native Gateway release without patches' }
if ($manifest.gateway_branch) {
    $prepare = @('-I','-B',"$PSScriptRoot/prepare_gateway_checkout.py",'--gateway',$gw,'--source',$GatewaySource,'--target',$manifest.gateway)
    if ($manifest.gateway_branch -cne $pair.gateway.oap_branch -or
        $manifest.worker_dependency -ne $pair.gateway.worker_dependency) {
        throw 'Expected a native OAP Gateway and an independent pinned Worker SDK'
    }
    $prepare += '--oap-branch'
    if ($ReuseHosts) { $prepare += '--verify-only' }
    Invoke-OpaStep uv (@('run','--no-project','--python','3.12','python') + $prepare)
} else {
    Confirm-OpaCheckout $gw $GatewaySource $manifest.gateway
}
Confirm-OpaCheckout $sw $WorkSwarmSource $manifest.jiuwenswarm
$sdk = $gw
if ($manifest.managed_launch -eq 1 -and $manifest.worker_dependency -and !$PSBoundParameters.ContainsKey('PersonalWeb')) {
    $PersonalWeb = $true
}
if ($PersonalWeb -or $manifest.worker_dependency) {
    if ($manifest.worker_dependency -ne $pair.gateway.worker_dependency) {
        throw 'Use a release with the selected Worker SDK pin'
    }
    $sdk = $env:OPA_WORKER_GATEWAY_ROOT
    if (!$sdk) { $sdk = Join-Path $runtime "worker-gateway-$($manifest.worker_dependency.Substring(0,9))" }
    $sdk = Resolve-OpaPath $sdk
    Confirm-OpaCheckout $sdk $GatewaySource $manifest.worker_dependency
}
if ($PersonalWeb -or !$DependenciesOnly) {
    Invoke-OpaStep uv @('run','--no-project','--python','3.12','python','-I','-B',"$PSScriptRoot/prepare_web.py",'--native',$sw)
}
if ($ReuseHosts) {
    if (!$GatewayPython) { $GatewayPython = Join-Path $root "$($pair.venv)/Scripts/python.exe" }
    if (!$WorkerPython) { $WorkerPython = Join-Path $runtime "worker-$($pair.jiuwenswarm.version)/Scripts/python.exe" }
    $gp = (Resolve-Path -LiteralPath $GatewayPython).Path
    $wp = (Resolve-Path -LiteralPath $WorkerPython).Path
    foreach ($python in $gp,$wp) {
        Invoke-OpaStep uv @('--no-config','pip','check','--python',$python)
    }
} else {
    if ($GatewayPython -or $WorkerPython) { throw 'Use -ReuseHosts with existing Python environments.' }
    if (!$env:UV_CACHE_DIR) { $env:UV_CACHE_DIR = Join-Path $runtime 'uv-cache' }
    $deps = Join-Path $runtime "zip-hosts-$([Guid]::NewGuid().ToString('N').Substring(0,8))"
    $gp = Join-Path $deps 'gateway/Scripts/python.exe'
    $wp = Join-Path $deps 'worker/Scripts/python.exe'
    foreach ($role in 'gateway','worker') {
        Invoke-OpaStep uv @('venv','--python','3.12',(Join-Path $deps $role))
        $python = if ($role -eq 'worker') { $wp } else { $gp }
        $override = Join-Path $deps "$role-overrides.txt"
        Invoke-OpaStep $python @('-B',"$PSScriptRoot/host_overrides.py",'--gateway',$gw,'--native',$sw,'--role',$role,'--output',$override,'--verified-zip-hosts')
        $options = @('--no-config','pip','install','--python',$python,'--no-sources','--overrides',$override)
        if ($role -eq 'worker') { $options += @('-e',$sw,'playwright') }
        else { $options += @('-e',$gw,'-r',"$root/requirements.txt",'aiohttp==3.14.5','mcp>=1.30,<2') }
        Invoke-OpaStep uv $options
        Invoke-OpaStep uv @('--no-config','pip','check','--python',$python)
    }
}
if (!$SkipTui) {
    Push-Location (Join-Path $sw 'jiuwenswarm/channels/tui/frontend')
    try { Invoke-OpaStep npm @('ci'); Invoke-OpaStep npm @('run','build') } finally { Pop-Location }
}
$options = @('-I','-B',"$PSScriptRoot/install_archive.py",'--zip',$zip,'--sha256',$ArchiveSha256,'--publisher',$Publisher,
             '--gateway',$gw,'--native',$sw,'--worker-python',$wp,'--home',$InstanceHome)
if ($DependenciesOnly) { $options += '--dependencies-only' }
if ($PersonalWeb) { $options += @('--personal-web','--worker-gateway-root',$sdk) }
Invoke-OpaStep $gp $options
& "$PSScriptRoot/activate.ps1" -InstanceHome $InstanceHome
