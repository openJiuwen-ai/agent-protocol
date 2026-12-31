[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$InstanceHome,
    [Parameter(Mandatory)][string]$Publisher,
    [ValidateSet("all","gateway","worker")][string]$Target = "all",
    [ValidateSet("relay","direct")][string]$Profile = "relay",
    [string]$GatewayRoot, [string]$GatewayPython,
    [string]$SwarmRoot, [string]$WorkerPython,
    [string]$Account, [string]$Agent, [string]$Profiles, [string]$Binding,
    [switch]$Web, [switch]$DependenciesOnly,
    [switch]$PersonalWeb, [string]$OpaAccounts, [string]$WorkerGatewayRoot,
    [string]$ExistingConfig, [string]$GatewayDataDir,
    [switch]$DryRun, [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
$python = if ($Target -eq "worker") { $WorkerPython } else { $GatewayPython }
if (!$python) { throw "Supply the Python executable for the selected host." }
$options = @("--home", $InstanceHome, "--publisher", $Publisher, "--target", $Target, "--profile", $Profile)
$parameters = @{
    "gateway-root" = $GatewayRoot
    "gateway-python" = $GatewayPython
    "swarm-root" = $SwarmRoot
    "worker-python" = $WorkerPython
    "worker-gateway-root" = $WorkerGatewayRoot
    "opa-accounts" = $OpaAccounts
    "account" = $Account
    "agent" = $Agent
    "profiles" = $Profiles
    "binding" = $Binding
    "existing-config" = $ExistingConfig
    "gateway-data-dir" = $GatewayDataDir
}
foreach ($item in $parameters.GetEnumerator()) {
    if ($item.Value) { $options += @("--$($item.Key)", $item.Value) }
}
if ($DependenciesOnly) { $options += "--dependencies-only" }
if ($Web) { $options += "--web" }
if ($PersonalWeb) { $options += "--personal-web" }
if ($DryRun) { $options += "--dry-run" }
if ($Uninstall) { $options += "--uninstall" }
& $python -I -B (Join-Path $PSScriptRoot 'install.py') @options
if ($LASTEXITCODE) { throw "OPA installation failed ($LASTEXITCODE)" }
