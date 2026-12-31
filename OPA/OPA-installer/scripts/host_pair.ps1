# Select a complete, pinned pair before either Python environment exists.
$versions = Get-Content -LiteralPath "$PSScriptRoot/host_versions.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$version = $env:OPA_JIUWENSWARM_VERSION
if (-not $version) { return $versions.current }
$pair = @($versions.current) + @($versions.additional) | Where-Object { $_.jiuwenswarm.version -eq $version }
if (-not $pair) { throw "Unsupported OPA_JIUWENSWARM_VERSION: $version" }
return $pair
