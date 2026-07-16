[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$BackupRoot,
    [string]$StatusDatabasePath = "C:\Projects\status-page\apps\api\data\status.db",
    [string]$TracoRoot = "C:\Projects\Traco Urbano",
    [string]$SampleProjectPath,
    [int]$DailyRetention = 14,
    [int]$WeeklyRetention = 8,
    [int]$MonthlyRetention = 12,
    [int]$LocalRetention = 3,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($BackupRoot)) {
    $BackupRoot = Join-Path $root "storage\service-backups"
}
if ([string]::IsNullOrWhiteSpace($SampleProjectPath)) {
    $SampleProjectPath = Join-Path $root "storage\restore-sample-project"
}
$isDryRun = $DryRun -or $WhatIfPreference
$startedAt = (Get-Date).ToUniversalTime()
$versionId = $startedAt.ToString("yyyyMMddTHHmmssZ")

if ($isDryRun) {
    [ordered]@{
        status = "what-if"
        version = $versionId
        backup_root = [System.IO.Path]::GetFullPath($BackupRoot)
        daily_retention = $DailyRetention
        weekly_retention = $WeeklyRetention
        monthly_retention = $MonthlyRetention
        local_retention = $LocalRetention
    } | ConvertTo-Json -Compress
    exit 0
}

$cryptRemote = $env:RCLONE_CRYPT_REMOTE
$clipiaDatabaseUrl = $env:CLIPIA_DATABASE_URL
$tracoDatabaseUrl = $env:TRACO_DATABASE_URL
if ([string]::IsNullOrWhiteSpace($cryptRemote) -or -not $cryptRemote.Contains(":")) {
    throw "RCLONE_CRYPT_REMOTE must name a configured rclone crypt remote"
}
if ([string]::IsNullOrWhiteSpace($clipiaDatabaseUrl)) {
    throw "CLIPIA_DATABASE_URL is required in the process environment"
}
if ([string]::IsNullOrWhiteSpace($tracoDatabaseUrl)) {
    throw "TRACO_DATABASE_URL is required in the process environment"
}
if (-not (Test-Path -LiteralPath $StatusDatabasePath -PathType Leaf)) {
    throw "Status-page SQLite database does not exist: $StatusDatabasePath"
}
if ($LocalRetention -lt 3) {
    throw "LocalRetention cannot be less than the required three newest verified backups"
}

function Invoke-Rclone {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)

    & rclone @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "rclone $($Arguments[0]) failed with exit code $LASTEXITCODE"
    }
}

function Assert-SafeLocalVersionPath {
    param([System.IO.DirectoryInfo]$Candidate, [string]$ResolvedBackupRoot)

    if ($Candidate.Name -notmatch '^\d{8}T\d{6}Z$') {
        throw "Refusing non-version backup directory: $($Candidate.FullName)"
    }
    $candidateFull = [System.IO.Path]::GetFullPath($Candidate.FullName).TrimEnd('\')
    $rootFull = [System.IO.Path]::GetFullPath($ResolvedBackupRoot).TrimEnd('\')
    $candidateParent = [System.IO.Path]::GetDirectoryName($candidateFull).TrimEnd('\')
    if (-not [string]::Equals($candidateParent, $rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing backup directory outside the resolved backup root: $candidateFull"
    }
    return $candidateFull
}

function Get-VerifiedMarker {
    param([System.IO.DirectoryInfo]$Candidate, [string]$ResolvedBackupRoot, [string]$DailyRemoteRoot)

    $candidateFull = Assert-SafeLocalVersionPath -Candidate $Candidate -ResolvedBackupRoot $ResolvedBackupRoot
    $markerPath = Join-Path $candidateFull ".offsite-verified.json"
    if (-not (Test-Path -LiteralPath $markerPath -PathType Leaf)) {
        return $null
    }
    try {
        $marker = Get-Content -LiteralPath $markerPath -Raw | ConvertFrom-Json
    }
    catch {
        return $null
    }
    $expectedRemotePath = "$DailyRemoteRoot/$($Candidate.Name)"
    if ($marker.version -ne $Candidate.Name -or $marker.remote_path -ne $expectedRemotePath) {
        return $null
    }
    return $marker
}

function Get-WeekPeriod {
    param([datetime]$Date)

    $calendar = [System.Globalization.CultureInfo]::InvariantCulture.Calendar
    $week = $calendar.GetWeekOfYear(
        $Date,
        [System.Globalization.CalendarWeekRule]::FirstFourDayWeek,
        [System.DayOfWeek]::Monday
    )
    return "{0}-W{1:D2}" -f $Date.Year, $week
}

function Get-MonthPeriod {
    param([datetime]$Date)
    return $Date.ToString("yyyy-MM")
}

function Test-RemotePeriodMarker {
    param([string]$Destination, [string]$ExpectedPeriod)

    $markerJson = (& rclone cat "$Destination/.period-verified.json" 2>$null | Out-String)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($markerJson)) {
        return $false
    }
    try {
        $periodMarker = $markerJson | ConvertFrom-Json
    }
    catch {
        return $false
    }
    return $periodMarker.period -eq $ExpectedPeriod -and $periodMarker.remote_path -eq $Destination
}

function Ensure-PeriodBackup {
    param(
        [string]$BucketRoot,
        [string]$Period,
        [string]$LocalVersion,
        [string]$CurrentVersion
    )

    Invoke-Rclone "mkdir" $BucketRoot
    $existing = @(rclone lsf $BucketRoot "--dirs-only") | ForEach-Object { $_.TrimEnd('/') }
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to list period backups under $BucketRoot"
    }
    foreach ($existingVersion in ($existing | Where-Object { $_ -match "^$([regex]::Escape($Period))-\d{8}T\d{6}Z$" })) {
        if (Test-RemotePeriodMarker -Destination "$BucketRoot/$existingVersion" -ExpectedPeriod $Period) {
            return
        }
    }
    $destination = "$BucketRoot/$Period-$CurrentVersion"
    Invoke-Rclone "copy" $LocalVersion $destination "--checksum" "--immutable"
    Invoke-Rclone "cryptcheck" $LocalVersion $destination "--one-way"
    $periodMarkerDirectory = Join-Path $env:TEMP ("clipia-period-marker-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $periodMarkerDirectory | Out-Null
    $periodMarkerPath = Join-Path $periodMarkerDirectory ".period-verified.json"
    try {
        [ordered]@{
            period = $Period
            source_version = $CurrentVersion
            remote_path = $destination
            verified_at = (Get-Date).ToUniversalTime().ToString("o")
        } | ConvertTo-Json | Set-Content -LiteralPath $periodMarkerPath -Encoding UTF8
        Invoke-Rclone "copyto" $periodMarkerPath "$destination/.period-verified.json" "--immutable"
        Invoke-Rclone "cryptcheck" $periodMarkerDirectory $destination "--one-way" "--include" "/.period-verified.json"
    }
    finally {
        [System.IO.File]::Delete($periodMarkerPath)
        [System.IO.Directory]::Delete($periodMarkerDirectory, $false)
    }
}

function Remove-OldRemoteVersions {
    param([string]$BucketRoot, [int]$Keep, [string]$VersionPattern)

    Invoke-Rclone "mkdir" $BucketRoot
    $versions = @(rclone lsf $BucketRoot "--dirs-only") |
        ForEach-Object { $_.TrimEnd('/') } |
        Where-Object { $_ -match $VersionPattern } |
        Sort-Object -Descending
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to list remote backup versions under $BucketRoot"
    }
    foreach ($oldVersion in ($versions | Select-Object -Skip $Keep)) {
        $target = "$BucketRoot/$oldVersion"
        if ($PSCmdlet.ShouldProcess($target, "remove expired versioned remote backup")) {
            Invoke-Rclone "purge" $target
        }
    }
}

$resolvedBackupRoot = [System.IO.Path]::GetFullPath($BackupRoot)
$backupRootDrive = [System.IO.Path]::GetPathRoot($resolvedBackupRoot).TrimEnd('\')
if ([string]::Equals($resolvedBackupRoot.TrimEnd('\'), $backupRootDrive, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "BackupRoot cannot be a filesystem root"
}
$versionDirectory = Join-Path $resolvedBackupRoot $versionId
if (Test-Path -LiteralPath $versionDirectory) {
    throw "Versioned backup destination already exists: $versionDirectory"
}
$configurationDirectory = Join-Path $versionDirectory "configuration"
New-Item -ItemType Directory -Path $configurationDirectory -Force | Out-Null

$clipiaDump = Join-Path $versionDirectory "clipia.dump"
$tracoDump = Join-Path $versionDirectory "traco.dump"
$sqliteBackup = Join-Path $versionDirectory "status-page.sqlite"

& pg_dump --format=custom "--file=$clipiaDump" $clipiaDatabaseUrl
if ($LASTEXITCODE -ne 0) { throw "Clipia pg_dump failed with exit code $LASTEXITCODE" }
& pg_dump --format=custom "--file=$tracoDump" $tracoDatabaseUrl
if ($LASTEXITCODE -ne 0) { throw "Traco pg_dump failed with exit code $LASTEXITCODE" }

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
$dailyRemoteRoot = "$remoteRoot/daily"
$dailyDestination = "$dailyRemoteRoot/$versionId"
if ($PSCmdlet.ShouldProcess($dailyDestination, "upload and verify versioned daily service backup")) {
    Invoke-Rclone "copy" $versionDirectory $dailyDestination "--checksum" "--immutable"
    Invoke-Rclone "cryptcheck" $versionDirectory $dailyDestination "--one-way"
}

$markerPath = Join-Path $versionDirectory ".offsite-verified.json"
$markerTemporary = "$markerPath.tmp"
[ordered]@{
    version = $versionId
    remote_path = $dailyDestination
    verified_at = (Get-Date).ToUniversalTime().ToString("o")
} | ConvertTo-Json | Set-Content -LiteralPath $markerTemporary -Encoding UTF8
Move-Item -LiteralPath $markerTemporary -Destination $markerPath
Invoke-Rclone "copyto" $markerPath "$dailyDestination/.offsite-verified.json" "--immutable"
Invoke-Rclone "cryptcheck" $markerPath "$dailyDestination/.offsite-verified.json" "--one-way"

$weekPeriod = Get-WeekPeriod -Date $startedAt
$monthPeriod = Get-MonthPeriod -Date $startedAt
Ensure-PeriodBackup -BucketRoot "$remoteRoot/weekly" -Period $weekPeriod -LocalVersion $versionDirectory -CurrentVersion $versionId
Ensure-PeriodBackup -BucketRoot "$remoteRoot/monthly" -Period $monthPeriod -LocalVersion $versionDirectory -CurrentVersion $versionId

Remove-OldRemoteVersions -BucketRoot $dailyRemoteRoot -Keep $DailyRetention -VersionPattern '^\d{8}T\d{6}Z$'
Remove-OldRemoteVersions -BucketRoot "$remoteRoot/weekly" -Keep $WeeklyRetention -VersionPattern '^\d{4}-W\d{2}-\d{8}T\d{6}Z$'
Remove-OldRemoteVersions -BucketRoot "$remoteRoot/monthly" -Keep $MonthlyRetention -VersionPattern '^\d{4}-\d{2}-\d{8}T\d{6}Z$'

$verifiedLocalVersions = @(
    Get-ChildItem -LiteralPath $resolvedBackupRoot -Directory |
        Where-Object { $_.Name -match '^\d{8}T\d{6}Z$' } |
        Where-Object { $null -ne (Get-VerifiedMarker -Candidate $_ -ResolvedBackupRoot $resolvedBackupRoot -DailyRemoteRoot $dailyRemoteRoot) } |
        Sort-Object Name -Descending
)
foreach ($oldLocalVersion in ($verifiedLocalVersions | Select-Object -Skip $LocalRetention)) {
    $candidateFull = Assert-SafeLocalVersionPath -Candidate $oldLocalVersion -ResolvedBackupRoot $resolvedBackupRoot
    $marker = Get-VerifiedMarker -Candidate $oldLocalVersion -ResolvedBackupRoot $resolvedBackupRoot -DailyRemoteRoot $dailyRemoteRoot
    if ($null -eq $marker -or $marker.version -ne $oldLocalVersion.Name -or $marker.remote_path -ne "$dailyRemoteRoot/$($oldLocalVersion.Name)") {
        continue
    }
    if ($PSCmdlet.ShouldProcess($candidateFull, "remove same-version locally retained verified backup")) {
        Remove-Item -LiteralPath $candidateFull -Recurse -Force
    }
}

[ordered]@{
    status = "complete"
    version = $versionId
    local_destination = $versionDirectory
    daily_remote = $dailyDestination
    weekly_period = $weekPeriod
    monthly_period = $monthPeriod
    completed_at = (Get-Date).ToUniversalTime().ToString("o")
} | ConvertTo-Json -Depth 4 -Compress
