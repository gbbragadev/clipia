[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$PythonPath,
    [string]$StorageRoot,
    [Int64]$FreeSpaceReserve = 150GB,
    [int]$Limit = 100,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($StorageRoot)) {
    $StorageRoot = if (-not [string]::IsNullOrWhiteSpace($env:STORAGE_DIR)) {
        $env:STORAGE_DIR
    }
    else {
        Join-Path $root "storage"
    }
}
$isDryRun = $DryRun -or $WhatIfPreference

if ($isDryRun) {
    [ordered]@{
        status = "what-if"
        module = "scripts.archive_completed_jobs"
        storage_root = [System.IO.Path]::GetFullPath($StorageRoot)
        reserve_bytes = $FreeSpaceReserve
    } | ConvertTo-Json -Compress
    exit 0
}
if ([string]::IsNullOrWhiteSpace($env:CLIPIA_RCLONE_CRYPT_REMOTE) -or -not $env:CLIPIA_RCLONE_CRYPT_REMOTE.Contains(":")) {
    throw "CLIPIA_RCLONE_CRYPT_REMOTE must name a configured rclone crypt remote"
}
if (-not (Test-Path -LiteralPath $StorageRoot -PathType Container)) {
    throw "Clipia storage root does not exist: $StorageRoot"
}

$storagePath = [System.IO.DirectoryInfo](Resolve-Path -LiteralPath $StorageRoot).Path
if ([string]::IsNullOrWhiteSpace($PythonPath)) {
    $venvPython = Join-Path $root ".venv\Scripts\python.exe"
    $PythonPath = if (Test-Path -LiteralPath $venvPython) { $venvPython } else { "python" }
}

function Resolve-ApplicationCommit {
    $deployRevisionPath = Join-Path $root "DEPLOY_REVISION"
    $candidates = @(
        $env:DEPLOY_REVISION,
        $(if (Test-Path -LiteralPath $deployRevisionPath -PathType Leaf) {
            Get-Content -LiteralPath $deployRevisionPath -Raw
        }),
        $env:APP_GIT_SHA,
        $env:GIT_SHA
    )
    foreach ($candidate in $candidates) {
        $revision = ([string]$candidate).Trim()
        if (-not [string]::IsNullOrWhiteSpace($revision) -and $revision -ne "unknown") {
            return $revision
        }
    }

    $git = Get-Command git -ErrorAction SilentlyContinue
    if ($null -ne $git) {
        $gitOutput = & $git.Source -C $root rev-parse HEAD 2>$null
        $gitExitCode = $LASTEXITCODE
        $revision = ([string]($gitOutput | Select-Object -First 1)).Trim()
        if ($gitExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($revision)) {
            return $revision
        }
    }
    return ""
}

$applicationCommit = Resolve-ApplicationCommit
if ([string]::IsNullOrWhiteSpace($applicationCommit)) {
    throw "Unable to resolve the Clipia application commit"
}
$arguments = @(
    "-m",
    "scripts.archive_completed_jobs",
    "--application-commit",
    $applicationCommit,
    "--limit",
    $Limit,
    "--storage-root",
    $storagePath.FullName
)

if ($PSCmdlet.ShouldProcess($storagePath.FullName, "archive completed jobs and purge retention-eligible verified artifacts")) {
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
