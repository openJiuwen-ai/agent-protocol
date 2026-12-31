[CmdletBinding()]
param([Parameter(Mandatory)][string]$InstanceHome)
$ErrorActionPreference = 'Stop'
$zipHome = (Resolve-Path -LiteralPath $InstanceHome).Path
$receipt = Get-Content -LiteralPath "$zipHome/acceptance.json" -Raw -Encoding UTF8 | ConvertFrom-Json
& $receipt.gateway_python -I -B "$PSScriptRoot/release_profile.py" $zipHome
if ($LASTEXITCODE) { throw 'Invalid OPA acceptance installation' }
$pair = & "$PSScriptRoot/host_pair.ps1"
$env:OPA_ACCEPTANCE_HOME = $zipHome
$env:OPA_JIUWENSWARM_VERSION = $pair.jiuwenswarm.version
$env:OPA_GATEWAY_ROOT = $receipt.gateway
$env:OPA_WORKSWARM_ROOT = $receipt.swarm
$env:PYTHONPATH = "$($receipt.gateway);$zipHome\instance\gateway\lib;$zipHome\instance\gateway\vendor"
Write-Output "Use this terminal for acceptance. Gateway Python: $($receipt.gateway_python)"
