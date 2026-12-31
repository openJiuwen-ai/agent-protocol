[CmdletBinding()]
param(
    [switch]$TestKey,
    [string]$Key,
    [switch]$FromSource,
    [string]$Wheelhouse = $env:OPA_WHEELHOUSE,
    [string]$OutputDirectory,
    [string]$GatewaySource = 'https://gitcode.com/openJiuwen/agent-gateway.git',
    [string]$GatewayRoot,
    [switch]$OapBranch,
    [switch]$PassThru
)
$ErrorActionPreference = 'Stop'
if ([bool]$TestKey -eq [bool]$Key) { throw 'Specify exactly one of -TestKey or -Key PATH.' }
if ($FromSource -and !$TestKey) { throw '-FromSource requires -TestKey.' }
$installer = Split-Path -Parent $PSScriptRoot
$repo = Split-Path -Parent $installer
if (!$OutputDirectory) { $OutputDirectory = Join-Path $installer 'dist' }
if (!$Wheelhouse) { $Wheelhouse = Join-Path $repo '.test-runtime/opa-build-deps' }
if ($Key) { $Key = (Resolve-Path -LiteralPath $Key).Path }
$rev = git -C $installer rev-parse --short HEAD
if ($LASTEXITCODE) { throw 'Cannot resolve Git HEAD.' }
$wheels = Get-Content "$installer/dependencies.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$missing = $wheels.PSObject.Properties.Name | Where-Object { !(Test-Path -LiteralPath (Join-Path $Wheelhouse $_)) }
if ($missing) {
    & uv run --no-project --python 3.12 --with pip python -I -m pip download '--only-binary=:all:' --require-hashes --no-deps --dest $Wheelhouse -r "$installer/requirements.txt" | Out-Host
    if ($LASTEXITCODE) { throw 'Failed to download pinned Windows dependencies' }
}
$dir = (New-Item -ItemType Directory -Force -Path $OutputDirectory).FullName
$kind = if ($FromSource) { 'source' } else { 'wheel' }
$zip = Join-Path $dir "opa-$rev-$kind-$([guid]::NewGuid().ToString('N').Substring(0,8)).zip"
$selection = @('--gateway-source', $GatewaySource)
if ($GatewayRoot) { $selection += @('--gateway-root', $GatewayRoot) }
if ($PSBoundParameters.ContainsKey('OapBranch')) {
    if ($OapBranch) { $selection += '--oap-branch' } else { $selection += '--no-oap-branch' }
}
if ($TestKey) { $selection += '--test-key' } else { $selection += @('--key', $Key) }
$tools = @('--with', 'cryptography')
if ($FromSource) { $selection += '--test-sources' }
else { $tools += @('--with', 'setuptools>=68', '--with', 'wheel') }
$result = & uv run --no-project --python 3.12 @tools python -I -B "$installer/build.py" --json --dependencies $Wheelhouse --output $zip @selection
if ($LASTEXITCODE) { throw 'OPA ZIP build failed.' }
$hashes = $result | ConvertFrom-Json
if ($hashes.Publisher -notmatch '^[a-f0-9]{64}$' -or $hashes.ArchiveSha256 -ne (Get-FileHash -LiteralPath $zip).Hash) {
    throw 'Build fingerprint verification failed.'
}
$receipt = [IO.Path]::ChangeExtension($zip, '.json')
$hashes | ConvertTo-Json | Set-Content -LiteralPath $receipt -Encoding ascii
# Trust only hashes recorded by a local build, never an arbitrary adjacent JSON file.
$store = Join-Path $installer 'dist/.receipts'
New-Item -ItemType Directory -Force -Path $store | Out-Null
Copy-Item -LiteralPath $receipt -Destination (Join-Path $store "$($hashes.ArchiveSha256).json")
Write-Host "ZIP: $zip"
Write-Host "Fingerprints: $receipt"
if ($PassThru) {
    [pscustomobject]@{ PluginZip=$zip; Publisher=$hashes.Publisher; ArchiveSha256=$hashes.ArchiveSha256 }
} else {
    Write-Host ("From repository root: uv run --no-project --python 3.12 python OPA/quickstart/opa.py setup --plugin-zip '" + $zip.Replace("'", "''") + "'")
}
