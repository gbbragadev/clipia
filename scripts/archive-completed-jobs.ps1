[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$SourceRoot = (Join-Path (Split-Path -Parent $PSScriptRoot) "storage\archive-ready"),
    [Int64]$FreeSpaceReserve = 150GB,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$cryptRemote = $env:RCLONE_CRYPT_REMOTE
if ([string]::IsNullOrWhiteSpace($cryptRemote) -or -not $cryptRemote.Contains(":")) {
    throw "RCLONE_CRYPT_REMOTE must name a configured rclone crypt remote (for example, archive-crypt:)"
}
if (-not (Test-Path -LiteralPath $SourceRoot -PathType Container)) {
    throw "Archive source does not exist: $SourceRoot"
}

$sourcePath = [System.IO.DirectoryInfo](Resolve-Path -LiteralPath $SourceRoot).Path
if ($null -eq $sourcePath.Root -or [string]::IsNullOrWhiteSpace($sourcePath.Root.Name)) {
    throw "Archive source must be on a local volume so the reserve can be enforced"
}
$driveName = $sourcePath.Root.Name.TrimEnd("\").TrimEnd(":")
$drive = Get-PSDrive -Name $driveName -PSProvider FileSystem
if ($drive.Free -lt $FreeSpaceReserve) {
    throw "Free-space reserve breached: $($drive.Free) bytes available; $FreeSpaceReserve required"
}

$version = Get-Date -Format "yyyy/MM/dd/HHmmss"
$destination = "$($cryptRemote.TrimEnd('/'))/archives/$version"
$arguments = @("copy", $sourcePath.FullName, $destination, "--checksum", "--immutable")
if ($DryRun -or $WhatIfPreference) {
    $arguments += "--dry-run"
}

if ($PSCmdlet.ShouldProcess($destination, "rclone copy verified job archives")) {
    & rclone @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "rclone copy failed with exit code $LASTEXITCODE; all local artifacts were preserved"
    }
}

[ordered]@{
    status = if ($DryRun -or $WhatIfPreference) { "dry-run" } else { "copied" }
    source = $sourcePath.FullName
    destination = $destination
    reserve_bytes = $FreeSpaceReserve
    completed_at = (Get-Date).ToUniversalTime().ToString("o")
} | ConvertTo-Json -Compress
