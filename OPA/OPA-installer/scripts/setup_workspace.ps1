[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$AcceptanceRoot,
    [string]$PluginZip,
    [switch]$FromSource,
    [string]$FingerprintFile,
    [string]$Publisher,
    [string]$ArchiveSha256,
    [string]$Wheelhouse = $env:OPA_WHEELHOUSE,
    [string]$GatewayRoot = $env:OPA_GATEWAY_ROOT,
    [string]$NativeRoot = $env:OPA_WORKSWARM_ROOT,
    [string]$GatewaySource = 'https://gitcode.com/openJiuwen/agent-gateway.git',
    [switch]$OapBranch,
    [string]$WorkSwarmSource = 'https://gitcode.com/openJiuwen/jiuwenswarm.git',
    [string]$InstanceHome,
    [string]$GatewayPython, [string]$WorkerPython,
    [switch]$PersonalWeb, [switch]$ReuseHosts, [switch]$DependenciesOnly, [switch]$SkipTui = $true
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $AcceptanceRoot).Path
$installer = Split-Path -Parent $PSScriptRoot
$repo = Split-Path -Parent $root
$runtime = Join-Path $root '.test-runtime'
if ([bool]$PluginZip -eq [bool]$FromSource) {
    throw 'Specify exactly one input: -PluginZip <path.zip> or -FromSource.'
}
if ($FromSource) {
    if ($Publisher -or $ArchiveSha256 -or $FingerprintFile) { throw 'Fingerprints require -PluginZip.' }
} else {
    if ($PSBoundParameters.ContainsKey('OapBranch') -or $PSBoundParameters.ContainsKey('Wheelhouse')) {
        throw 'Use -OapBranch and -Wheelhouse only during a build or with -FromSource.'
    }
    if (!(Test-Path -LiteralPath $PluginZip -PathType Leaf) -or [IO.Path]::GetExtension($PluginZip) -ine '.zip') {
        throw "Expected an existing ZIP file: $PluginZip"
    }
    $zip = (Resolve-Path -LiteralPath $PluginZip).Path
    $digest = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($Publisher -or $ArchiveSha256) {
        if (!$Publisher -or !$ArchiveSha256 -or $FingerprintFile) { throw 'Supply both -Publisher and -ArchiveSha256, or only -FingerprintFile.' }
    } else {
        if (!$FingerprintFile) {
            $FingerprintFile = Join-Path $installer "dist/.receipts/$digest.json"
            if (!(Test-Path -LiteralPath $FingerprintFile -PathType Leaf)) {
                throw 'No matching local build record. Provide a trusted -FingerprintFile or -Publisher and -ArchiveSha256.'
            }
        }
        $hashes = Get-Content -LiteralPath $FingerprintFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $Publisher = $hashes.Publisher
        $ArchiveSha256 = $hashes.ArchiveSha256
    }
    if ($Publisher -notmatch '^[a-f0-9]{64}$' -or $digest -ne $ArchiveSha256) { throw 'Invalid publisher or ZIP SHA256 mismatch.' }
}
$pair = & "$PSScriptRoot/host_pair.ps1"
if (!$PSBoundParameters.ContainsKey('OapBranch')) { $OapBranch = $pair.gateway.use_oap_branch }
if (!$OapBranch -and !$GatewayRoot -and (Test-Path "$repo/../agent-gateway/pyproject.toml")) {
    $candidate = (Resolve-Path "$repo/../agent-gateway").Path
    if ((git -C $candidate rev-parse HEAD) -eq $pair.gateway.commit) { $GatewayRoot = $candidate }
}
if ($ReuseHosts -and !$GatewayPython -and !$WorkerPython -and $env:OPA_ACCEPTANCE_HOME) {
    $previous = Get-Content -LiteralPath "$env:OPA_ACCEPTANCE_HOME/acceptance.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    $GatewayPython = $previous.gateway_python
    $WorkerPython = $previous.worker_python
}
if ($ReuseHosts -and (!$GatewayPython -or !$WorkerPython)) {
    throw 'Use -ReuseHosts in an activated session or specify both -GatewayPython and -WorkerPython.'
}
if ($InstanceHome -and (Test-Path -LiteralPath $InstanceHome)) { throw "Instance already exists: $InstanceHome" }
if ($FromSource) {
    $build = & "$PSScriptRoot/build.ps1" -FromSource -TestKey -PassThru -Wheelhouse $Wheelhouse `
        -OutputDirectory "$runtime/archives" -GatewayRoot $GatewayRoot -GatewaySource $GatewaySource -OapBranch:$OapBranch
    $zip = $build.PluginZip
    $Publisher = $build.Publisher
    $ArchiveSha256 = $build.ArchiveSha256
}
$options = @{} + $PSBoundParameters
foreach ($name in 'AcceptanceRoot','Wheelhouse','OapBranch','FromSource','FingerprintFile') { $options.Remove($name) }
$options.GatewayRoot = $GatewayRoot
$options.SkipTui = $SkipTui
if ($ReuseHosts) {
    $options.GatewayPython = $GatewayPython
    $options.WorkerPython = $WorkerPython
}
$options.HostHome = $root
$options.PluginZip = $zip
$options.Publisher = $Publisher
$options.ArchiveSha256 = $ArchiveSha256
& "$installer/scripts/prepare_hosts.ps1" @options
