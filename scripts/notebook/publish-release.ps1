[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'Medium')]
param(
    [Parameter(Mandatory = $true)][string]$CandidateRoot,
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$ServicesRoot = 'C:\Services',
    [string]$TaskPrefix = 'AlwaysOn',
    [ValidateRange(2, 20)][int]$KeepReleases = 3,
    [switch]$SkipMigrations,
    # One-time first-cut opt-in. Automatic rollback may restart only the exact
    # unverified target captured from the active junction before mutation.
    [switch]$AllowUnverifiedCurrentRelease
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'release-common.ps1')
$mutex = $null
$entryTarget = $null
$entryRevision = $null
$entryWasLegacy = $false
$published = $false
$runtimeMutationStarted = $false
$maintenanceToResume = @()
$candidateInfo = $null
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
    $candidateInfo = Assert-ReleaseCandidate -CandidateRoot $CandidateRoot -ReleasesRoot $releases
    if (Test-Path -LiteralPath (Join-Path $candidateInfo.Path 'PUBLISHED.json')) {
        throw 'Candidate already has a published marker; use the explicit rollback entrypoint.'
    }

    # Complete preflight happens before migrations, task stops, junction changes or markers.
    Assert-ServiceTasksExist -TaskNames @($runtimeTasks + $maintenanceTasks)
    $entryTarget = Get-RecoverableJunctionTarget $active
    if ($entryTarget) {
        $entryTarget = Assert-DirectReleaseChild -Path $entryTarget -ReleasesRoot $releases
        Assert-PlainDirectory -Path $entryTarget -Label 'Current release target'
        $entryRevision = Get-ReleaseRevision -ReleaseRoot $entryTarget
        if (-not $entryRevision) {
            if (-not $AllowUnverifiedCurrentRelease) {
                throw 'Current release has no valid DEPLOY_REVISION; use the one-time bootstrap switch only after a verified backup.'
            }
            # Opt-in applies only to the exact junction target captured before
            # mutation. It is never used to select another unverified tree.
            $entryWasLegacy = $true
        }
    }
    if ($entryTarget -and $entryTarget -eq $candidateInfo.Path) {
        throw 'Candidate is already the active release.'
    }

    if (-not $PSCmdlet.ShouldProcess($active, "Publish revision $($candidateInfo.Revision)")) {
        [ordered]@{
            status = 'what-if'
            active_target = $candidateInfo.Path
            previous_target = $entryTarget
            revision = $candidateInfo.Revision
        } | ConvertTo-Json -Compress
        return
    }

    $releaseLease = New-ReleaseTransactionLease -ServicesRoot $services -Scope Clipia
    $maintenanceToResume = @(Suspend-ServiceTaskTriggers -TaskNames $maintenanceTasks)

    $runtimeMutationStarted = $true
    Stop-ClipiaReleaseRuntime -TaskNames $runtimeTasks -ActiveRoot $active `
        -AllowLegacyFrontend:$entryWasLegacy
    [void](Restore-PreviousServiceJunction -ActivePath $active)
    if (-not $SkipMigrations) {
        $savedEnvironment = Import-ReleaseMigrationEnvironment -SecretsPath $SecretsPath -ServicesRoot $services
        try {
            Push-Location $candidateInfo.Path
            try {
                & (Join-Path $candidateInfo.Path '.venv312\Scripts\python.exe') -m alembic upgrade head
                if ($LASTEXITCODE -ne 0) { throw 'Alembic migration failed.' }
            }
            finally { Pop-Location }
        }
        finally { Restore-ReleaseMigrationEnvironment -Saved $savedEnvironment }
    }

    [void](Switch-ServiceJunction -ActivePath $active -TargetPath $candidateInfo.Path `
        -ReleasesRoot $releases -Confirm:$false)
    Start-ClipiaReleaseRuntime -TaskPrefix $TaskPrefix -ActiveRoot $active `
        -ExpectedRevision $candidateInfo.Revision

    $publishedMarker = [ordered]@{
        schema_version = 1
        revision = $candidateInfo.Revision
        published_at = (Get-Date).ToUniversalTime().ToString('o')
        previous_target = $entryTarget
    }
    $markerPath = Join-Path $candidateInfo.Path 'PUBLISHED.json'
    $markerTemporary = "$markerPath.tmp"
    $publishedMarker | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $markerTemporary -Encoding UTF8
    Move-Item -LiteralPath $markerTemporary -Destination $markerPath -Force
    Complete-ServiceJunctionSwitch -ActivePath $active
    $published = $true
    try {
        Invoke-ReleaseRetention -ReleasesRoot $releases `
            -ProtectedTargets @((Get-JunctionTarget $active), $entryTarget) -KeepReleases $KeepReleases
    }
    catch {
        Write-Warning 'Release published, but retention cleanup was skipped after a safety check failed.'
    }
}
catch {
    $publishFailure = $_
    $rollbackFailure = $null
    if ($runtimeMutationStarted) {
        try {
            $stopTarget = Get-JunctionTarget $active
            $stopTargetIsLegacy = $entryWasLegacy -and $stopTarget -eq $entryTarget
            Stop-ClipiaReleaseRuntime -TaskNames $runtimeTasks -ActiveRoot $active `
                -AllowLegacyFrontend:$stopTargetIsLegacy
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
                if ($entryWasLegacy) {
                    Start-LegacyClipiaRuntime -TaskPrefix $TaskPrefix -ActiveRoot $active `
                        -ExpectedTarget $entryTarget
                }
                else {
                    Start-ClipiaReleaseRuntime -TaskPrefix $TaskPrefix -ActiveRoot $active `
                        -ExpectedRevision $entryRevision
                }
            }
            else {
                # A failed first deployment returns exactly to the initial no-release state.
                [void](Restore-PreviousServiceJunction -ActivePath $active)
                Remove-ServiceJunction -ActivePath $active
            }
        }
        catch { $rollbackFailure = $_ }
    }
    if ($rollbackFailure) {
        throw "Release failed and automatic rollback also failed: $($rollbackFailure.Exception.Message)"
    }
    throw $publishFailure
}
finally {
    try { Resume-ServiceTaskTriggers -TaskNames $maintenanceToResume }
    finally {
        try { Remove-OwnedReleaseTransactionLease -Lease $releaseLease }
        finally { if ($mutex) { Exit-ReleaseMutex -Mutex $mutex } }
    }
}

[ordered]@{
    status = 'published'
    active_target = Get-JunctionTarget (Join-Path (Resolve-AbsolutePath $ServicesRoot) 'clipia')
    previous_target = $entryTarget
    revision = $candidateInfo.Revision
} | ConvertTo-Json -Compress
