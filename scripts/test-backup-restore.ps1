[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupPath,
    [string]$DestinationRoot,
    [string]$ResultPath
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($DestinationRoot)) {
    $DestinationRoot = Join-Path $env:TEMP ("clipia-restore-" + [guid]::NewGuid().ToString("N"))
}
if ([string]::IsNullOrWhiteSpace($ResultPath)) {
    $ResultPath = Join-Path $root "storage\restore-tests\result.json"
}

$checks = [ordered]@{
    clipia_database = "pending"
    traco_database = "pending"
    status_database = "pending"
    sample_project = "pending"
}
$result = [ordered]@{
    status = "failed"
    backup_path = $BackupPath
    destination = $DestinationRoot
    started_at = (Get-Date).ToUniversalTime().ToString("o")
    completed_at = $null
    checks = $checks
    error = $null
}
$exitCode = 1
$createdDatabases = [System.Collections.Generic.List[string]]::new()
$adminDatabaseUrl = $null

function New-DatabaseUrl {
    param([string]$BaseUrl, [string]$DatabaseName)

    $builder = [System.UriBuilder]::new($BaseUrl)
    $builder.Path = "/$DatabaseName"
    return $builder.Uri.AbsoluteUri
}

try {
    if ($WhatIfPreference) {
        $result.status = "what-if"
        $exitCode = 0
    }
    else {
        $adminDatabaseUrl = $env:RESTORE_POSTGRES_ADMIN_URL
        if ([string]::IsNullOrWhiteSpace($adminDatabaseUrl)) {
            throw "RESTORE_POSTGRES_ADMIN_URL must point to the isolated restore PostgreSQL instance"
        }
        if (-not (Test-Path -LiteralPath $BackupPath -PathType Container)) {
            throw "Backup path does not exist: $BackupPath"
        }
        $result.backup_path = (Resolve-Path -LiteralPath $BackupPath).Path
        if (Test-Path -LiteralPath $DestinationRoot) {
            throw "Destination already exists; refusing to overwrite any restore data: $DestinationRoot"
        }

        $clipiaDump = Join-Path $BackupPath "clipia.dump"
        $tracoDump = Join-Path $BackupPath "traco.dump"
        $sqliteBackup = Join-Path $BackupPath "status-page.sqlite"
        $sampleProject = Join-Path $BackupPath "sample-project"
        foreach ($requiredPath in @($clipiaDump, $tracoDump, $sqliteBackup, $sampleProject)) {
            if (-not (Test-Path -LiteralPath $requiredPath)) {
                throw "Restore fixture is incomplete: $requiredPath"
            }
        }

        $suffix = [guid]::NewGuid().ToString("N")
        $clipiaDatabase = "restore_clipia_$suffix"
        $tracoDatabase = "restore_traco_$suffix"
        $clipiaRestoreUrl = New-DatabaseUrl -BaseUrl $adminDatabaseUrl -DatabaseName $clipiaDatabase
        $tracoRestoreUrl = New-DatabaseUrl -BaseUrl $adminDatabaseUrl -DatabaseName $tracoDatabase
        $sqliteDestination = Join-Path $DestinationRoot "status-page-restored.sqlite"
        $projectDestination = Join-Path $DestinationRoot "sample-project"

        if (-not $PSCmdlet.ShouldProcess($DestinationRoot, "create isolated backup restore destination")) {
            throw "Restore destination was not approved"
        }
        New-Item -ItemType Directory -Path $DestinationRoot | Out-Null

        & createdb "--maintenance-db=$adminDatabaseUrl" $clipiaDatabase
        if ($LASTEXITCODE -ne 0) { throw "createdb failed for isolated Clipia restore" }
        $createdDatabases.Add($clipiaDatabase)
        & pg_restore --exit-on-error --no-owner --no-privileges "--dbname=$clipiaRestoreUrl" $clipiaDump
        if ($LASTEXITCODE -ne 0) { throw "pg_restore failed for Clipia" }
        $checks.clipia_database = "restored"

        & createdb "--maintenance-db=$adminDatabaseUrl" $tracoDatabase
        if ($LASTEXITCODE -ne 0) { throw "createdb failed for isolated Traco restore" }
        $createdDatabases.Add($tracoDatabase)
        & pg_restore --exit-on-error --no-owner --no-privileges "--dbname=$tracoRestoreUrl" $tracoDump
        if ($LASTEXITCODE -ne 0) { throw "pg_restore failed for Traco" }
        $checks.traco_database = "restored"

        $escapedBackupPath = $sqliteBackup.Replace("'", "''")
        & sqlite3 $sqliteDestination ".restore '$escapedBackupPath'"
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $sqliteDestination)) {
            throw "SQLite restore failed"
        }
        $quickCheckOutput = @(& sqlite3 $sqliteDestination "PRAGMA quick_check;")
        $quickCheckExit = $LASTEXITCODE
        $normalizedQuickCheck = @($quickCheckOutput | ForEach-Object { $_.ToString().Trim() } | Where-Object { $_ })
        if ($quickCheckExit -ne 0 -or $normalizedQuickCheck.Count -ne 1 -or $normalizedQuickCheck[0] -ne "ok") {
            throw "SQLite quick_check returned: $($normalizedQuickCheck -join '; ')"
        }
        $checks.status_database = "restored"

        Copy-Item -LiteralPath $sampleProject -Destination $projectDestination -Recurse
        if (-not (Test-Path -LiteralPath $projectDestination -PathType Container)) {
            throw "Sample project restore failed"
        }
        $checks.sample_project = "restored"

        $result.status = "complete"
        $exitCode = 0
    }
}
catch {
    $result.error = $_.Exception.Message
}
finally {
    if (-not [string]::IsNullOrWhiteSpace($adminDatabaseUrl)) {
        foreach ($databaseName in $createdDatabases) {
            & dropdb --if-exists "--maintenance-db=$adminDatabaseUrl" $databaseName 2>$null
        }
    }
    $result.completed_at = (Get-Date).ToUniversalTime().ToString("o")
    $resultFullPath = [System.IO.Path]::GetFullPath($ResultPath)
    $resultDirectory = [System.IO.Path]::GetDirectoryName($resultFullPath)
    $originalWhatIfPreference = $WhatIfPreference
    $WhatIfPreference = $false
    try {
        if (-not (Test-Path -LiteralPath $resultDirectory)) {
            New-Item -ItemType Directory -Path $resultDirectory -Force | Out-Null
        }
        $result | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $resultFullPath -Encoding UTF8
    }
    finally {
        $WhatIfPreference = $originalWhatIfPreference
    }
}

exit $exitCode
