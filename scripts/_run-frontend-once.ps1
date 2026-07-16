param(
    [Parameter(Mandatory = $true)][string]$Root,
    [Parameter(Mandatory = $true)][string]$DistDir,
    [Parameter(Mandatory = $true)][int]$Port,
    [Parameter(Mandatory = $true)][string]$LogPath
)

$ErrorActionPreference = "Stop"
$frontendRoot = Join-Path $Root "frontend"
. (Join-Path $PSScriptRoot "_frontend-standalone-runtime.ps1")
$runtime = Prepare-FrontendStandaloneRuntime -FrontendRoot $frontendRoot -DistDir $DistDir

New-Item -ItemType Directory -Path (Split-Path -Parent $LogPath) -Force | Out-Null
Set-Location $runtime.WorkingDirectory
$env:PORT = "$Port"
$env:HOSTNAME = "127.0.0.1"
& node.exe $runtime.ServerPath *>&1 | Out-File -Append -Encoding utf8 $LogPath
exit $LASTEXITCODE
