Set-StrictMode -Version Latest

. (Join-Path $PSScriptRoot 'release-common.ps1')

function Test-LiveReleaseTransactionLease {
    param(
        [Parameter(Mandatory = $true)]$Lease,
        [Parameter(Mandatory = $true)]$LeaseItem
    )

    try {
        if ([int]$Lease.schema_version -ne 1 -or
            [string]$Lease.scope -notin @('Clipia', 'StatusPage', 'Traco') -or
            [string]::IsNullOrWhiteSpace([string]$Lease.transaction_id) -or
            [int]$Lease.pid -lt 1) {
            return $false
        }
        $processStarted = [DateTimeOffset]::Parse(
            [string]$Lease.process_started_at_utc,
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        ).ToUniversalTime()
        $created = [DateTimeOffset]::Parse(
            [string]$Lease.created_at_utc,
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        ).ToUniversalTime()
        $now = [DateTimeOffset]::UtcNow
        $createdAge = ($now - $created).TotalMinutes
        $fileAge = ($now - [DateTimeOffset]$LeaseItem.LastWriteTimeUtc).TotalMinutes
        if ($createdAge -lt -1 -or $fileAge -lt -1 -or $createdAge -gt 30 -or $fileAge -gt 30) {
            return $false
        }
        $ownerProcess = Get-Process -Id ([int]$Lease.pid) -ErrorAction Stop
        $actualStart = ([DateTimeOffset]$ownerProcess.StartTime.ToUniversalTime()).ToUniversalTime()
        return [Math]::Abs(($actualStart - $processStarted).TotalSeconds) -le 1
    }
    catch { return $false }
}

function New-SecondaryReleaseTransactionLease {
    param(
        [Parameter(Mandatory = $true)][string]$ServicesRoot,
        [Parameter(Mandatory = $true)]
        [ValidateSet('StatusPage', 'Traco')]
        [string]$Scope
    )

    $services = Resolve-AbsolutePath $ServicesRoot
    Assert-PlainDirectory -Path $services -Label 'Services root'
    $leasePath = Assert-PathWithin `
        -Path (Join-Path $services '.always-on-release-transaction.json') -Parent $services
    if (Test-Path -LiteralPath $leasePath) {
        $leaseItem = Get-Item -LiteralPath $leasePath -Force
        if ($leaseItem.PSIsContainer -or ($leaseItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Release transaction lease path is not a plain file.'
        }
        $existingLease = $null
        try { $existingLease = Get-Content -LiteralPath $leasePath -Raw | ConvertFrom-Json }
        catch { }
        if ($existingLease -and (Test-LiveReleaseTransactionLease -Lease $existingLease -LeaseItem $leaseItem)) {
            throw 'Another live release transaction lease already exists.'
        }
        Remove-Item -LiteralPath $leasePath -Force
    }

    $ownerProcess = Get-Process -Id $PID -ErrorAction Stop
    $processStarted = ([DateTimeOffset]$ownerProcess.StartTime.ToUniversalTime()).ToUniversalTime().ToString('o')
    $transactionId = [Guid]::NewGuid().ToString('D')
    $payload = [ordered]@{
        schema_version = 1
        transaction_id = $transactionId
        scope = $Scope
        pid = [int]$PID
        process_started_at_utc = $processStarted
        created_at_utc = [DateTimeOffset]::UtcNow.ToString('o')
    }
    $temporaryPath = "$leasePath.$transactionId.tmp"
    try {
        $payload | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $temporaryPath -Encoding UTF8
        Move-Item -LiteralPath $temporaryPath -Destination $leasePath -Force
    }
    finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue
        }
    }
    return [pscustomobject]@{
        Path = $leasePath
        TransactionId = $transactionId
        Pid = [int]$PID
        ProcessStartedAtUtc = $processStarted
    }
}

function Remove-OwnedSecondaryReleaseTransactionLease {
    param([AllowNull()]$LeaseOwner)

    if (-not $LeaseOwner -or -not (Test-Path -LiteralPath $LeaseOwner.Path -PathType Leaf)) { return }
    try {
        $leaseItem = Get-Item -LiteralPath $LeaseOwner.Path -Force
        if ($leaseItem.Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
        $lease = Get-Content -LiteralPath $LeaseOwner.Path -Raw | ConvertFrom-Json
        if ([string]$lease.transaction_id -eq [string]$LeaseOwner.TransactionId -and
            [int]$lease.pid -eq [int]$LeaseOwner.Pid -and
            [string]$lease.process_started_at_utc -eq [string]$LeaseOwner.ProcessStartedAtUtc) {
            Remove-Item -LiteralPath $LeaseOwner.Path -Force
        }
    }
    catch {
        # An unreadable or replaced lease is not ours to delete.
    }
}

function Get-SecondaryServiceSpec {
    param(
        [Parameter(Mandatory = $true)]
        [ValidateSet('StatusPage', 'Traco')]
        [string]$Service,
        [Parameter(Mandatory = $true)]
        [string]$TaskPrefix
    )

    if ($Service -eq 'StatusPage') {
        return [pscustomobject]@{
            Service = 'StatusPage'
            CandidatePrefix = 'clipia-status-page-'
            ActiveName = 'status-page'
            TaskName = "$TaskPrefix-StatusPage"
            RequiredFiles = @(
                'apps\api\status-page.exe',
                'apps\api\config.yaml'
            )
            Listeners = @(
                [pscustomobject]@{
                    Port = 8000
                    CommandPattern = '(?i)(?:^|[\\/"\s])status-page\.exe(?:["\s]|$)'
                }
            )
            HttpContracts = @(
                [pscustomobject]@{
                    Url = 'http://127.0.0.1:8000/api/health'
                    ExpectedStatusValue = 'ok'
                }
            )
        }
    }

    return [pscustomobject]@{
        Service = 'Traco'
        CandidatePrefix = 'clipia-traco-'
        ActiveName = 'traco-urbano'
        TaskName = "$TaskPrefix-Traco-Stack"
        RequiredFiles = @(
            'scripts\run-notebook-services.ps1',
            'infra\docker-compose.yml',
            'apps\engine\.venv\Scripts\python.exe',
            'apps\engine\app\main.py',
            'apps\web\package.json',
            'apps\web\node_modules\.bin\next.cmd',
            'apps\web\.next\BUILD_ID',
            'apps\landing\package.json',
            'apps\landing\node_modules\.bin\next.cmd',
            'apps\landing\.next\BUILD_ID'
        )
        Listeners = @(
            [pscustomobject]@{
                Port = 8010
                CommandPattern = '(?i)\buvicorn\b.*\bapp\.main:app\b'
            },
            [pscustomobject]@{
                Port = 3010
                CommandPattern = '(?i)(?:\bnext(?:\.cmd)?\b|next[\\/]dist[\\/]bin[\\/]next).*\bstart\b.*(?:--port(?:=|\s+))3010\b'
            },
            [pscustomobject]@{
                Port = 3011
                CommandPattern = '(?i)(?:\bnext(?:\.cmd)?\b|next[\\/]dist[\\/]bin[\\/]next).*\bstart\b.*(?:--port(?:=|\s+))3011\b'
            }
        )
        HttpContracts = @(
            [pscustomobject]@{
                Url = 'http://127.0.0.1:8010/health'
                ExpectedStatusValue = 'ok'
            },
            [pscustomobject]@{
                Url = 'http://127.0.0.1:3010/app/api/health/deep'
                ExpectedStatusValue = 'healthy'
            },
            [pscustomobject]@{
                Url = 'http://127.0.0.1:3011/'
                ExpectedStatusValue = $null
            }
        )
    }
}

function Get-SecondaryReleaseContentFiles([string]$ReleaseRoot) {
    return @(Get-ChildItem -LiteralPath $ReleaseRoot -File -Force -Recurse -ErrorAction Stop |
        Where-Object { $_.Name -notin @('RELEASE-MANIFEST.json', 'PUBLISHED.json', 'PUBLISHED.json.tmp') } |
        Sort-Object FullName)
}

function Assert-SecondaryReleaseCandidate {
    param(
        [Parameter(Mandatory = $true)][string]$CandidateRoot,
        [Parameter(Mandatory = $true)][string]$ReleasesRoot,
        [Parameter(Mandatory = $true)]
        [ValidateSet('StatusPage', 'Traco')]
        [string]$Service,
        [string]$TaskPrefix = 'AlwaysOn',
        [switch]$RequirePublished
    )

    $spec = Get-SecondaryServiceSpec -Service $Service -TaskPrefix $TaskPrefix
    $releases = Resolve-AbsolutePath $ReleasesRoot
    $candidate = Assert-PathWithin -Path $CandidateRoot -Parent $releases
    if ((Resolve-AbsolutePath (Split-Path -Parent $candidate)) -ne $releases -or
        -not (Split-Path -Leaf $candidate).StartsWith($spec.CandidatePrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Candidate must be a direct $($spec.CandidatePrefix)* child of the releases root."
    }
    Assert-NoReparsePoints -Root $candidate
    Assert-NoReleaseSecrets -Root $candidate

    foreach ($required in @('SOURCE_REVISION', 'DEPLOY_REVISION', 'RELEASE-MANIFEST.json') + $spec.RequiredFiles) {
        if (-not (Test-Path -LiteralPath (Join-Path $candidate $required) -PathType Leaf)) {
            throw 'Secondary release candidate is incomplete.'
        }
    }

    try {
        $manifest = Get-Content -LiteralPath (Join-Path $candidate 'RELEASE-MANIFEST.json') -Raw |
            ConvertFrom-Json
    }
    catch { throw 'Secondary release manifest is invalid.' }

    $revision = Get-ReleaseRevision -ReleaseRoot $candidate
    $sourceRevision = (Get-Content -LiteralPath (Join-Path $candidate 'SOURCE_REVISION') -Raw).Trim()
    if ([int]$manifest.schema_version -ne 1 -or
        [string]::IsNullOrWhiteSpace([string]$manifest.created_at)) {
        throw 'Secondary release manifest schema is invalid.'
    }
    if (-not $revision -or [string]$manifest.revision -ne $revision -or $sourceRevision -ne $revision) {
        throw 'Secondary release revision does not match its source and manifest.'
    }
    if ([string]$manifest.service -ne $spec.Service) {
        throw 'Secondary release service does not match the selected service.'
    }
    if ($null -eq $manifest.critical_files -or @($manifest.critical_files).Count -eq 0) {
        throw 'Secondary release manifest has no file hashes.'
    }

    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($entry in @($manifest.critical_files)) {
        $relative = [string]$entry.path
        $expected = [string]$entry.sha256
        if ([string]::IsNullOrWhiteSpace($relative) -or [IO.Path]::IsPathRooted($relative)) {
            throw 'Secondary release manifest contains an invalid path.'
        }
        $contentPath = Assert-PathWithin -Path (Join-Path $candidate $relative) -Parent $candidate
        if (-not $seen.Add($contentPath)) { throw 'Secondary release manifest contains duplicate paths.' }
        if (-not (Test-Path -LiteralPath $contentPath -PathType Leaf)) {
            throw 'Secondary release manifest references a missing file.'
        }
        if ($expected -notmatch '^[0-9A-Fa-f]{64}$') {
            throw 'Secondary release manifest contains an invalid hash.'
        }
        $actual = (Get-FileHash -LiteralPath $contentPath -Algorithm SHA256).Hash
        if ($actual -ne $expected) { throw 'Secondary release hash verification failed.' }
    }

    $contentFiles = @(Get-SecondaryReleaseContentFiles -ReleaseRoot $candidate)
    if ($seen.Count -ne $contentFiles.Count) {
        throw 'Secondary release manifest does not cover the complete candidate tree.'
    }
    foreach ($file in $contentFiles) {
        if (-not $seen.Contains((Resolve-AbsolutePath $file.FullName))) {
            throw 'Secondary release manifest does not cover the complete candidate tree.'
        }
    }

    if ($RequirePublished) {
        $markerPath = Join-Path $candidate 'PUBLISHED.json'
        if (-not (Test-Path -LiteralPath $markerPath -PathType Leaf)) {
            throw 'Secondary rollback target was never published successfully.'
        }
        try { $published = Get-Content -LiteralPath $markerPath -Raw | ConvertFrom-Json }
        catch { throw 'Secondary published marker is invalid.' }
        if ([string]$published.service -ne $spec.Service -or
            [string]$published.revision -ne $revision -or
            [string]::IsNullOrWhiteSpace([string]$published.published_at)) {
            throw 'Secondary published marker does not match the candidate.'
        }
    }

    return [pscustomobject]@{
        Path = $candidate
        Revision = $revision
        Manifest = $manifest
        Spec = $spec
    }
}

function Get-SecondaryListenerProcessIds {
    param([Parameter(Mandatory = $true)]$Spec)

    $processIds = [Collections.Generic.HashSet[int]]::new()
    foreach ($listener in @($Spec.Listeners)) {
        foreach ($connection in @(Get-NetTCPConnection -LocalPort $listener.Port -State Listen -ErrorAction SilentlyContinue)) {
            $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($connection.OwningProcess)" `
                -ErrorAction SilentlyContinue
            if (-not $process -or [string]::IsNullOrWhiteSpace([string]$process.CommandLine) -or
                [string]$process.CommandLine -notmatch [string]$listener.CommandPattern) {
                throw "Port $($listener.Port) is owned by an unexpected process; refusing to terminate it."
            }
            [void]$processIds.Add([int]$connection.OwningProcess)
        }
    }
    return @($processIds)
}

function Stop-SecondaryRuntime {
    param([Parameter(Mandatory = $true)]$Spec)

    # Validate ownership before mutating the scheduled task. Validate again
    # after the stop to close the listener-replacement race.
    [void](Get-SecondaryListenerProcessIds -Spec $Spec)
    Set-ServiceTasksState -TaskNames @($Spec.TaskName) -State Stop
    Start-Sleep -Seconds 3
    $processIds = @(Get-SecondaryListenerProcessIds -Spec $Spec)

    foreach ($processId in $processIds) {
        Stop-Process -Id $processId -Force -ErrorAction Stop
    }

    $deadline = (Get-Date).AddSeconds(15)
    do {
        $busy = @($Spec.Listeners | Where-Object {
            Get-NetTCPConnection -LocalPort $_.Port -State Listen -ErrorAction SilentlyContinue
        })
        if ($busy.Count -eq 0) { return }
        Start-Sleep -Seconds 1
    } while ((Get-Date) -lt $deadline)
    throw 'Secondary service listeners did not stop within the safety timeout.'
}

function Wait-SecondaryHttpContract {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [string]$ExpectedStatusValue,
        [int]$TimeoutSeconds = 120
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 8
            if ($response.StatusCode -eq 200) {
                if (-not $ExpectedStatusValue) { return }
                $payload = $response.Content | ConvertFrom-Json
                if ([string]$payload.status -eq $ExpectedStatusValue) { return }
            }
        }
        catch { }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    throw 'Secondary service HTTP contract did not become ready.'
}

function Start-SecondaryRuntime {
    param(
        [Parameter(Mandatory = $true)]$Spec,
        [Parameter(Mandatory = $true)][string]$ActivePath,
        [Parameter(Mandatory = $true)][string]$ExpectedTarget
    )

    $activeTarget = Get-JunctionTarget $ActivePath
    if ($activeTarget -ne (Resolve-AbsolutePath $ExpectedTarget)) {
        throw 'Active secondary service junction does not match the expected release.'
    }
    Set-ServiceTasksState -TaskNames @($Spec.TaskName) -State Start
    foreach ($contract in @($Spec.HttpContracts)) {
        Wait-SecondaryHttpContract -Url $contract.Url `
            -ExpectedStatusValue $contract.ExpectedStatusValue -TimeoutSeconds 120
    }
    [void](Get-SecondaryListenerProcessIds -Spec $Spec)
    $task = Get-ScheduledTask -TaskName $Spec.TaskName -ErrorAction Stop
    if ([string]$task.State -ne 'Running') {
        throw 'Secondary service task exited after its HTTP contracts became ready.'
    }
}

function Restore-SecondaryEntryRelease {
    param(
        [Parameter(Mandatory = $true)]$Spec,
        [Parameter(Mandatory = $true)][string]$ActivePath,
        [Parameter(Mandatory = $true)][string]$ReleasesRoot,
        [AllowNull()][string]$EntryTarget
    )

    Stop-SecondaryRuntime -Spec $Spec
    if ($EntryTarget) {
        $restored = Restore-PreviousServiceJunction -ActivePath $ActivePath
        if (-not $restored) {
            $current = Get-JunctionTarget $ActivePath
            if ($current -ne (Resolve-AbsolutePath $EntryTarget)) {
                [void](Switch-ServiceJunction -ActivePath $ActivePath -TargetPath $EntryTarget `
                    -ReleasesRoot $ReleasesRoot -Confirm:$false)
                Complete-ServiceJunctionSwitch -ActivePath $ActivePath
            }
        }
        Start-SecondaryRuntime -Spec $Spec -ActivePath $ActivePath -ExpectedTarget $EntryTarget
    }
    else {
        [void](Restore-PreviousServiceJunction -ActivePath $ActivePath)
        Remove-ServiceJunction -ActivePath $ActivePath
    }
}

function Invoke-SecondaryReleaseRetention {
    param(
        [Parameter(Mandatory = $true)][string]$ReleasesRoot,
        [Parameter(Mandatory = $true)]$Spec,
        [Parameter(Mandatory = $true)][string[]]$ProtectedTargets,
        [Parameter(Mandatory = $true)][ValidateRange(2, 20)][int]$KeepReleases
    )

    $protected = @($ProtectedTargets | Where-Object { $_ } |
        ForEach-Object { Resolve-AbsolutePath $_ } | Select-Object -Unique)
    $additionalToKeep = [Math]::Max(0, $KeepReleases - $protected.Count)
    $eligible = @()
    foreach ($directory in @(Get-ChildItem -LiteralPath $ReleasesRoot -Directory -Force)) {
        $path = Resolve-AbsolutePath $directory.FullName
        if ($path -in $protected -or
            -not $directory.Name.StartsWith($Spec.CandidatePrefix, [StringComparison]::OrdinalIgnoreCase) -or
            ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            continue
        }
        try {
            [void](Assert-SecondaryReleaseCandidate -CandidateRoot $path -ReleasesRoot $ReleasesRoot `
                -Service $Spec.Service -RequirePublished)
            $eligible += $directory
        }
        catch {
            # Unpublished or invalid candidates remain quarantined for manual inspection.
            continue
        }
    }
    $oldReleases = @($eligible | Sort-Object {
        (Get-Item -LiteralPath (Join-Path $_.FullName 'PUBLISHED.json')).LastWriteTimeUtc
    } -Descending | Select-Object -Skip $additionalToKeep)
    foreach ($oldRelease in $oldReleases) {
        Remove-SafeReleaseTree -Path $oldRelease.FullName -ReleasesRoot $ReleasesRoot
    }
}
