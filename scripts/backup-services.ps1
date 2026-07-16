[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$BackupRoot = (Join-Path (Split-Path -Parent $PSScriptRoot) "storage\service-backups"),
    [string]$StatusDatabasePath = "C:\Projects\status-page\apps\api\data\status.db",
    [string]$TracoRoot = "C:\Projects\Traco Urbano",
    [string]$SampleProjectPath = (Join-Path (Split-Path -Parent $PSScriptRoot) "storage\restore-sample-project"),
    [int]$DailyRetention = 14,
    [int]$WeeklyRetention = 8,
    [int]$MonthlyRetention = 12,
    [int]$LocalRetention = 3,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$cryptRemote = $env:RCLONE_CRYPT_REMOTE
$clipiaDatabaseUrl = $env:CLIPIA_DATABASE_URL
$tracoDatabaseUrl = $env:TRACO_DATABASE_URL
$isDryRun = $DryRun -or $WhatIfPreference

if ([string]::IsNullOrWhiteSpace($cryptRemote) -or -not $cryptRemote.Contains(":")) {
    throw "RCLONE_CRYPT_REMOTE must name a configured rclone crypt remote"
}
if (-not $isDryRun) {
    if ([string]::IsNullOrWhiteSpace($clipiaDatabaseUrl)) {
        throw "CLIPIA_DATABASE_URL is required in the process environment"
    }
    if ([string]::IsNullOrWhiteSpace($tracoDatabaseUrl)) {
        throw "TRACO_DATABASE_URL is required in the process environment"
    }
    if (-not (Test-Path -LiteralPath $StatusDatabasePath -PathType Leaf)) {
        throw "Status-page SQLite database does not exist: $StatusDatabasePath"
    }
}

$startedAt = (Get-Date).ToUniversalTime()
$versionId = $startedAt.ToString("yyyyMMddTHHmmssZ")
$versionDirectory = Join-Path $BackupRoot $versionId
$clipiaDump = Join-Path $versionDirectory "clipia.dump"
$tracoDump = Join-Path $versionDirectory "traco.dump"
$sqliteBackup = Join-Path $versionDirectory "status-page.sqlite"
$configurationDirectory = Join-Path $versionDirectory "configuration"

if ($isDryRun) {
    [ordered]@{
        status = "dry-run"
        version = $versionId
        local_destination = $versionDirectory
        completed_at = (Get-Date).ToUniversalTime().ToString("o")
    } | ConvertTo-Json -Compress
    exit 0
}
if (Test-Path -LiteralPath $versionDirectory) {
    throw "Versioned backup destination already exists: $versionDirectory"
}

function Invoke-RcloneCopy {
    param([string]$Source, [string]$Destination)

    $arguments = @("copy", $Source, $Destination, "--checksum", "--immutable")
    & rclone @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "rclone copy failed for $Destination with exit code $LASTEXITCODE"
    }
}

function Remove-OldRemoteVersions {
    param([string]$BucketRoot, [int]$Keep)

    $versions = @(& rclone lsf $BucketRoot "--dirs-only") |
        ForEach-Object { $_.TrimEnd("/") } |
        Where-Object { $_ } |
        Sort-Object -Descending
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to list remote backup versions under $BucketRoot"
    }
    foreach ($oldVersion in ($versions | Select-Object -Skip $Keep)) {
        $target = "$BucketRoot/$oldVersion"
        if ($PSCmdlet.ShouldProcess($target, "remove expired versioned remote backup")) {
            & rclone purge $target
            if ($LASTEXITCODE -ne 0) {
                throw "Unable to remove expired remote backup $target"
            }
        }
    }
}

New-Item -ItemType Directory -Path $configurationDirectory -Force | Out-Null

# Two independent pg_dump -Fc snapshots; credentials remain environment-provided.
& pg_dump --format=custom "--file=$clipiaDump" $clipiaDatabaseUrl
if ($LASTEXITCODE -ne 0) {
    throw "Clipia pg_dump failed with exit code $LASTEXITCODE"
}
& pg_dump --format=custom "--file=$tracoDump" $tracoDatabaseUrl
if ($LASTEXITCODE -ne 0) {
    throw "Traco pg_dump failed with exit code $LASTEXITCODE"
}

$escapedSqlitePath = $sqliteBackup.Replace("'", "''")
& sqlite3 $StatusDatabasePath ".backup '$escapedSqlitePath'"
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $sqliteBackup)) {
    throw "SQLite backup API failed; the live WAL database was not copied"
}

$configurationFiles = @(
    (Join-Path $root "docker-compose.yml"),
    (Join-Path $root "alembic.ini"),
    (Join-Path $TracoRoot "infra\docker-compose.yml"),
    (Join-Path $TracoRoot "apps\web\.env.example"),
    (Join-Path $PSScriptRoot "archive-completed-jobs.ps1"),
    (Join-Path $PSScriptRoot "backup-services.ps1"),
    (Join-Path $PSScriptRoot "test-backup-restore.ps1")
)
foreach ($configurationFile in $configurationFiles) {
    if (Test-Path -LiteralPath $configurationFile -PathType Leaf) {
        Copy-Item -LiteralPath $configurationFile -Destination $configurationDirectory
    }
}
if (Test-Path -LiteralPath $SampleProjectPath -PathType Container) {
    Copy-Item -LiteralPath $SampleProjectPath -Destination (Join-Path $versionDirectory "sample-project") -Recurse
}

$remoteRoot = "$($cryptRemote.TrimEnd('/'))/service-backups"
$remoteBuckets = [System.Collections.Generic.List[string]]::new()
$remoteBuckets.Add("daily")
if ($startedAt.DayOfWeek -eq [System.DayOfWeek]::Sunday) {
    $remoteBuckets.Add("weekly")
}
if ($startedAt.Day -eq 1) {
    $remoteBuckets.Add("monthly")
}

foreach ($bucket in $remoteBuckets) {
    $remoteDestination = "$remoteRoot/$bucket/$versionId"
    if ($PSCmdlet.ShouldProcess($remoteDestination, "upload versioned service backup")) {
        Invoke-RcloneCopy -Source $versionDirectory -Destination $remoteDestination
    }
}

foreach ($bucket in @("daily", "weekly", "monthly")) {
    $bucketRoot = "$remoteRoot/$bucket"
    if ($PSCmdlet.ShouldProcess($bucketRoot, "ensure versioned retention bucket exists")) {
        & rclone mkdir $bucketRoot
        if ($LASTEXITCODE -ne 0) {
            throw "Unable to create remote retention bucket $bucketRoot"
        }
    }
}

Remove-OldRemoteVersions -BucketRoot "$remoteRoot/daily" -Keep $DailyRetention
Remove-OldRemoteVersions -BucketRoot "$remoteRoot/weekly" -Keep $WeeklyRetention
Remove-OldRemoteVersions -BucketRoot "$remoteRoot/monthly" -Keep $MonthlyRetention

$localVersions = @(Get-ChildItem -LiteralPath $BackupRoot -Directory | Sort-Object Name -Descending)
foreach ($oldLocalVersion in ($localVersions | Select-Object -Skip $LocalRetention)) {
    if ($PSCmdlet.ShouldProcess($oldLocalVersion.FullName, "remove expired local version after verified offsite copy")) {
        Remove-Item -LiteralPath $oldLocalVersion.FullName -Recurse -Force
    }
}

[ordered]@{
    status = "complete"
    version = $versionId
    local_destination = $versionDirectory
    remote_buckets = @($remoteBuckets)
    completed_at = (Get-Date).ToUniversalTime().ToString("o")
} | ConvertTo-Json -Depth 4 -Compress
