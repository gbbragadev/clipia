<#
Emergency first-cut recovery (legacy release only):
  .\rollback-release.ps1 -TargetRelease <exact codex-previous target> `
      -AllowUnverifiedPreviousRelease

The switch is rejected unless clipia.codex-previous still captures that exact
target. Normal rollback targets continue to require a verified PUBLISHED.json.
#>
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
    [Parameter(Mandatory = $true)][string]$TargetRelease,
    [string]$ServicesRoot = 'C:\Services',
    [string]$TaskPrefix = 'AlwaysOn',
    [switch]$AllowUnverifiedPreviousRelease
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'release-common.ps1')
$mutex = $null
$entryTarget = $null
$entryRevision = $null
$runtimeMutationStarted = $false
$maintenanceToResume = @()
$targetInfo = $null
$legacyEmergency = $false
$capturedRollback = $false
$releaseLease = $null
$runtimeTasks = @(
    "$TaskPrefix-Clipia-API",
    "$TaskPrefix-Clipia-Beat",
    "$TaskPrefix-Clipia-Control",
    "$TaskPrefix-Clipia-Dispatch",
    "$TaskPrefix-Clipia-RenderNotebook",
    "$TaskPrefix-Clipia-Frontend",
    "$TaskPrefix-Ops-Companion"
)
$maintenanceTasks = @(
    "$TaskPrefix-Archive",
    "$TaskPrefix-Backup",
    "$TaskPrefix-RestoreDrill",
    "$TaskPrefix-RecoverData"
)

function New-ReleaseTransactionLease {
    param(
        [Parameter(Mandatory = $true)][string]$ServicesRoot,
        [Parameter(Mandatory = $true)]
        [ValidateSet('Clipia', 'StatusPage', 'Traco')]
        [string]$Scope
    )

    $leasePath = Assert-PathWithin `
        -Path (Join-Path $ServicesRoot '.always-on-release-transaction.json') -Parent $ServicesRoot
    if (Test-Path -LiteralPath $leasePath) {
        $existingItem = Get-Item -LiteralPath $leasePath -Force
        if ($existingItem.PSIsContainer -or
            ($existingItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Existing release transaction lease is not a plain file.'
        }
        try {
            $existing = Get-Content -LiteralPath $leasePath -Raw | ConvertFrom-Json
            $existingStart = [DateTimeOffset]::Parse([string]$existing.process_started_at_utc).ToUniversalTime()
            $existingCreated = [DateTimeOffset]::Parse([string]$existing.created_at_utc).ToUniversalTime()
            $existingPid = [int]$existing.pid
            if ([int]$existing.schema_version -ne 1 -or $existingPid -lt 1 -or
                [string]$existing.scope -notin @('Clipia', 'StatusPage', 'Traco') -or
                [string]::IsNullOrWhiteSpace([string]$existing.transaction_id)) {
                throw 'invalid'
            }
        }
        catch { throw 'Existing release transaction lease is invalid; refusing to replace it automatically.' }
        $existingProcess = Get-Process -Id $existingPid -ErrorAction SilentlyContinue
        $existingOwnerAlive = $false
        if ($existingProcess) {
            try {
                $existingOwnerAlive = [Math]::Abs((
                    $existingProcess.StartTime.ToUniversalTime() - $existingStart.UtcDateTime
                ).TotalSeconds) -le 1
            }
            catch { $existingOwnerAlive = $false }
        }
        $now = [DateTimeOffset]::UtcNow
        $existingFresh = ($now - $existingCreated).TotalMinutes -ge -1 -and
            ($now - $existingCreated).TotalMinutes -le 30 -and
            ($now - [DateTimeOffset]$existingItem.LastWriteTimeUtc).TotalMinutes -ge -1 -and
            ($now - [DateTimeOffset]$existingItem.LastWriteTimeUtc).TotalMinutes -le 30
        if ($existingOwnerAlive -and $existingFresh) {
            throw 'Another live release transaction owns the durable lease.'
        }
        Remove-Item -LiteralPath $leasePath -Force
    }

    $owner = Get-Process -Id $PID -ErrorAction Stop
    $transactionId = [Guid]::NewGuid().ToString('D')
    $payload = [ordered]@{
        schema_version = 1
        transaction_id = $transactionId
        scope = $Scope
        pid = [int]$PID
        process_started_at_utc = $owner.StartTime.ToUniversalTime().ToString('o')
        created_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    }
    $temporaryPath = "$leasePath.$PID.$transactionId.tmp"
    try {
        $payload | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $temporaryPath -Encoding UTF8
        Move-Item -LiteralPath $temporaryPath -Destination $leasePath -ErrorAction Stop
    }
    finally { Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue }
    return [pscustomobject]@{
        Path = $leasePath
        TransactionId = $transactionId
        Pid = [int]$PID
        ProcessStartedAtUtc = [string]$payload.process_started_at_utc
    }
}

function Remove-OwnedReleaseTransactionLease {
    param($Lease)
    if ($null -eq $Lease -or -not (Test-Path -LiteralPath $Lease.Path)) { return }
    try {
        $item = Get-Item -LiteralPath $Lease.Path -Force
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Write-Warning 'Release transaction lease changed type; leaving it for manual recovery.'
            return
        }
        $current = Get-Content -LiteralPath $Lease.Path -Raw | ConvertFrom-Json
        if ([string]$current.transaction_id -ne [string]$Lease.TransactionId -or
            [int]$current.pid -ne [int]$Lease.Pid -or
            [string]$current.process_started_at_utc -ne [string]$Lease.ProcessStartedAtUtc) {
            Write-Warning 'Release transaction lease ownership changed; refusing to remove another transaction lease.'
            return
        }
        Remove-Item -LiteralPath $Lease.Path -Force
    }
    catch { Write-Warning 'Could not remove the owned release transaction lease; startup remains fail-closed.' }
}

try {
    $mutex = Enter-ReleaseMutex
    $services = Resolve-AbsolutePath $ServicesRoot
    $releases = Assert-PathWithin -Path (Join-Path $services 'releases') -Parent $services
    Assert-PlainDirectory -Path $releases -Label 'Releases root'
    $active = Assert-PathWithin -Path (Join-Path $services 'clipia') -Parent $services

    # All failure-prone discovery happens before the first runtime mutation.
    Assert-ServiceTasksExist -TaskNames @($runtimeTasks + $maintenanceTasks)
    $currentActiveTarget = Get-JunctionTarget $active
    $previousLink = "$active.codex-previous"
    $nextLink = "$active.codex-next"
    $capturedPreviousTarget = if (Test-Path -LiteralPath $previousLink) {
        Get-JunctionTarget $previousLink
    } else { $null }

    if ($AllowUnverifiedPreviousRelease) {
        if (-not $capturedPreviousTarget) {
            throw 'Emergency legacy rollback requires the durable codex-previous pointer.'
        }
        $legacyTarget = Assert-DirectReleaseChild -Path $TargetRelease -ReleasesRoot $releases
        if ($legacyTarget -ne (Resolve-AbsolutePath $capturedPreviousTarget)) {
            throw 'Emergency legacy rollback is restricted to the captured codex-previous target.'
        }
        if (Test-Path -LiteralPath (Join-Path $legacyTarget 'PUBLISHED.json') -PathType Leaf) {
            [void](Assert-ReleaseCandidate -CandidateRoot $legacyTarget `
                -ReleasesRoot $releases -RequirePublished)
            throw 'Captured previous target is verified; use normal rollback without the legacy opt-in.'
        }
        Assert-NoReparsePoints -Root $legacyTarget
        foreach ($required in @(
            '.venv312\Scripts\python.exe', 'scripts\_run-backend.ps1',
            'scripts\_run-worker.ps1', 'scripts\_run-frontend.ps1',
            'scripts\notebook\ops_companion.py', 'frontend\.next\standalone\server.js'
        )) {
            if (-not (Test-Path -LiteralPath (Join-Path $legacyTarget $required) -PathType Leaf)) {
                throw 'Captured legacy rollback target is missing a required runtime file.'
            }
        }
        # The candidate remains recoverable if legacy startup fails. A hard
        # crash in the tiny rename gap can leave it under codex-next instead of
        # the active junction, so both durable pointers are understood.
        $recoveryCandidateTarget = $currentActiveTarget
        if (-not $recoveryCandidateTarget -and (Test-Path -LiteralPath $nextLink)) {
            $recoveryCandidateTarget = Get-JunctionTarget $nextLink
        }
        if (-not $recoveryCandidateTarget) {
            throw 'Interrupted release has no recoverable candidate target.'
        }
        $entryInfo = Assert-ReleaseCandidate -CandidateRoot $recoveryCandidateTarget -ReleasesRoot $releases
        $entryTarget = $entryInfo.Path
        $entryRevision = $entryInfo.Revision
        $targetInfo = [pscustomobject]@{ Path = $legacyTarget; Revision = $null }
        $legacyEmergency = $true
    }
    else {
        $targetInfo = Assert-ReleaseCandidate -CandidateRoot $TargetRelease `
            -ReleasesRoot $releases -RequirePublished
        if ($capturedPreviousTarget) {
            if ($targetInfo.Path -ne (Resolve-AbsolutePath $capturedPreviousTarget)) {
                throw 'Interrupted release rollback is restricted to its captured codex-previous target.'
            }
            $recoveryCandidateTarget = $currentActiveTarget
            if (-not $recoveryCandidateTarget -and (Test-Path -LiteralPath $nextLink)) {
                $recoveryCandidateTarget = Get-JunctionTarget $nextLink
            }
            if (-not $recoveryCandidateTarget) {
                throw 'Interrupted release has no recoverable candidate target.'
            }
            $entryInfo = Assert-ReleaseCandidate -CandidateRoot $recoveryCandidateTarget `
                -ReleasesRoot $releases
            $entryTarget = $entryInfo.Path
            $entryRevision = $entryInfo.Revision
            $capturedRollback = $true
        }
        else {
            if (-not $currentActiveTarget) { throw 'Active release junction is missing.' }
            $entryTarget = Assert-DirectReleaseChild -Path $currentActiveTarget -ReleasesRoot $releases
            Assert-PlainDirectory -Path $entryTarget -Label 'Current release target'
            $entryRevision = Get-ReleaseRevision -ReleaseRoot $entryTarget
            if (-not $entryRevision) {
                throw 'Current release has no valid DEPLOY_REVISION; refusing unverifiable rollback.'
            }
        }
    }
    if (-not $legacyEmergency -and -not $capturedRollback -and $entryTarget -eq $targetInfo.Path) {
        [ordered]@{
            status = 'already-active'
            active_target = $entryTarget
            revision = $targetInfo.Revision
        } | ConvertTo-Json -Compress
        return
    }

    if (-not $PSCmdlet.ShouldProcess($active, "Roll back to revision $($targetInfo.Revision)")) {
        [ordered]@{
            status = 'what-if'
            active_target = $targetInfo.Path
            previous_target = $entryTarget
            revision = $targetInfo.Revision
        } | ConvertTo-Json -Compress
        return
    }

    $releaseLease = New-ReleaseTransactionLease -ServicesRoot $services -Scope Clipia
    $maintenanceToResume = @(Suspend-ServiceTaskTriggers -TaskNames $maintenanceTasks)
    $runtimeMutationStarted = $true
    Stop-ClipiaReleaseRuntime -TaskNames $runtimeTasks -ActiveRoot $active
    if ($legacyEmergency -or $capturedRollback) {
        if (-not (Restore-PreviousServiceJunction -ActivePath $active)) {
            throw 'Captured rollback pointer disappeared before cutover.'
        }
        if (Test-Path -LiteralPath $nextLink) {
            if ((Get-JunctionTarget $nextLink) -ne (Resolve-AbsolutePath $entryTarget)) {
                throw 'Interrupted codex-next pointer does not match the recoverable candidate.'
            }
            Remove-ServiceJunction -ActivePath $nextLink
        }
        if ($legacyEmergency) {
            Start-LegacyClipiaRuntime -TaskPrefix $TaskPrefix -ActiveRoot $active `
                -ExpectedTarget $targetInfo.Path
        }
        else {
            Start-ClipiaReleaseRuntime -TaskPrefix $TaskPrefix -ActiveRoot $active `
                -ExpectedRevision $targetInfo.Revision
        }
    }
    else {
        [void](Switch-ServiceJunction -ActivePath $active -TargetPath $targetInfo.Path `
            -ReleasesRoot $releases -Confirm:$false)
        Start-ClipiaReleaseRuntime -TaskPrefix $TaskPrefix -ActiveRoot $active `
            -ExpectedRevision $targetInfo.Revision
        Complete-ServiceJunctionSwitch -ActivePath $active
    }
}
catch {
    $rollbackFailure = $_
    $recoveryFailure = $null
    if ($runtimeMutationStarted) {
        try {
            Stop-ClipiaReleaseRuntime -TaskNames $runtimeTasks -ActiveRoot $active
            $services = Resolve-AbsolutePath $ServicesRoot
            $releases = Assert-PathWithin -Path (Join-Path $services 'releases') -Parent $services
            $active = Assert-PathWithin -Path (Join-Path $services 'clipia') -Parent $services
            if ($entryTarget) {
                $currentTarget = Get-JunctionTarget $active
                if ($currentTarget -ne $entryTarget) {
                    if (-not (Restore-PreviousServiceJunction -ActivePath $active)) {
                        [void](Switch-ServiceJunction -ActivePath $active -TargetPath $entryTarget `
                            -ReleasesRoot $releases -Confirm:$false)
                        Complete-ServiceJunctionSwitch -ActivePath $active
                    }
                }
                Start-ClipiaReleaseRuntime -TaskPrefix $TaskPrefix -ActiveRoot $active `
                    -ExpectedRevision $entryRevision
            }
            else {
                [void](Restore-PreviousServiceJunction -ActivePath $active)
                Remove-ServiceJunction -ActivePath $active
            }
        }
        catch { $recoveryFailure = $_ }
    }
    if ($recoveryFailure) {
        throw "Rollback failed and restoring the entry release also failed: $($recoveryFailure.Exception.Message)"
    }
    throw $rollbackFailure
}
finally {
    try { Resume-ServiceTaskTriggers -TaskNames $maintenanceToResume }
    finally {
        try { Remove-OwnedReleaseTransactionLease -Lease $releaseLease }
        finally { if ($mutex) { Exit-ReleaseMutex -Mutex $mutex } }
    }
}

[ordered]@{
    status = if ($legacyEmergency) { 'rolled-back-legacy-emergency' } else { 'rolled-back' }
    active_target = Get-JunctionTarget (Join-Path (Resolve-AbsolutePath $ServicesRoot) 'clipia')
    previous_target = $entryTarget
    revision = $targetInfo.Revision
} | ConvertTo-Json -Compress
