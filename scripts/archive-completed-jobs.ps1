[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$PythonPath,
    [Int64]$FreeSpaceReserve = 150GB,
    [int]$Limit = 100,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$storageRoot = Join-Path $root "storage"
$isDryRun = $DryRun -or $WhatIfPreference

if ($isDryRun) {
    [ordered]@{
        status = "what-if"
        module = "scripts.archive_completed_jobs"
        storage_root = $storageRoot
        reserve_bytes = $FreeSpaceReserve
    } | ConvertTo-Json -Compress
    exit 0
}
if ([string]::IsNullOrWhiteSpace($env:RCLONE_CRYPT_REMOTE) -or -not $env:RCLONE_CRYPT_REMOTE.Contains(":")) {
    throw "RCLONE_CRYPT_REMOTE must name a configured rclone crypt remote"
}
if (-not (Test-Path -LiteralPath $storageRoot -PathType Container)) {
    throw "Clipia storage root does not exist: $storageRoot"
}

$storagePath = [System.IO.DirectoryInfo](Resolve-Path -LiteralPath $storageRoot).Path
$driveName = $storagePath.Root.Name.TrimEnd("\").TrimEnd(":")
$drive = Get-PSDrive -Name $driveName -PSProvider FileSystem
if ($drive.Free -lt $FreeSpaceReserve) {
    throw "Free-space reserve breached: $($drive.Free) bytes available; $FreeSpaceReserve required"
}
if ([string]::IsNullOrWhiteSpace($PythonPath)) {
    $venvPython = Join-Path $root ".venv\Scripts\python.exe"
    $PythonPath = if (Test-Path -LiteralPath $venvPython) { $venvPython } else { "python" }
}

$applicationCommit = (& git -C $root rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($applicationCommit)) {
    throw "Unable to resolve the Clipia application commit"
}
$arguments = @(
    "-m",
    "scripts.archive_completed_jobs",
    "--application-commit",
    $applicationCommit,
    "--limit",
    $Limit
)

if ($PSCmdlet.ShouldProcess($storageRoot, "archive completed jobs and purge retention-eligible verified artifacts")) {
    Push-Location $root
    try {
        & $PythonPath @arguments
        if ($LASTEXITCODE -ne 0) {
            throw "Completed-job archive lifecycle failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }
}
