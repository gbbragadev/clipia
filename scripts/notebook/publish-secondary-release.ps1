[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'Medium')]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('StatusPage', 'Traco')]
    [string]$Service,
    [Parameter(Mandatory = $true)][string]$CandidateRoot,
    [string]$ServicesRoot = 'C:\Services',
    [string]$TaskPrefix = 'AlwaysOn',
    [ValidateRange(2, 20)][int]$KeepReleases = 3
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'secondary-release-common.ps1')

$mutex = $null
$entryTarget = $null
$runtimeMutationStarted = $false
$stopCompleted = $false
$junctionMutationStarted = $false
$candidateInfo = $null
$leaseOwner = $null

try {
    $mutex = Enter-ReleaseMutex
    $services = Resolve-AbsolutePath $ServicesRoot
    $releases = Assert-PathWithin -Path (Join-Path $services 'releases') -Parent $services
    Assert-PlainDirectory -Path $releases -Label 'Releases root'
    $candidateInfo = Assert-SecondaryReleaseCandidate -CandidateRoot $CandidateRoot `
        -ReleasesRoot $releases -Service $Service -TaskPrefix $TaskPrefix
    $spec = $candidateInfo.Spec
    $active = Assert-PathWithin -Path (Join-Path $services $spec.ActiveName) -Parent $services

    if (Test-Path -LiteralPath (Join-Path $candidateInfo.Path 'PUBLISHED.json') -PathType Leaf) {
        throw 'Candidate already has a published marker; use the explicit secondary rollback entrypoint.'
    }

    Assert-ServiceTasksExist -TaskNames @($spec.TaskName)
    $entryTarget = Get-RecoverableJunctionTarget $active
    if ($entryTarget) {
        $entryTarget = Assert-PathWithin -Path $entryTarget -Parent $releases
        Assert-PlainDirectory -Path $entryTarget -Label 'Current secondary release target'
    }
    if ($entryTarget -and $entryTarget -eq $candidateInfo.Path -and
        -not (Test-Path -LiteralPath "$(Resolve-AbsolutePath $active).codex-previous")) {
        throw 'Candidate is already active without a completed published transaction.'
    }

    if (-not $PSCmdlet.ShouldProcess($active, "Publish $Service revision $($candidateInfo.Revision)")) {
        [ordered]@{
            status = 'what-if'
            service = $Service
            active_target = $candidateInfo.Path
            previous_target = $entryTarget
            revision = $candidateInfo.Revision
        } | ConvertTo-Json -Compress
        return
    }

    [void](Get-SecondaryListenerProcessIds -Spec $spec)
    $leaseOwner = New-SecondaryReleaseTransactionLease -ServicesRoot $services -Scope $Service
    $runtimeMutationStarted = $true
    Stop-SecondaryRuntime -Spec $spec
    $stopCompleted = $true
    [void](Restore-PreviousServiceJunction -ActivePath $active)
    $junctionMutationStarted = $true
    [void](Switch-ServiceJunction -ActivePath $active -TargetPath $candidateInfo.Path `
        -ReleasesRoot $releases -Confirm:$false)
    Start-SecondaryRuntime -Spec $spec -ActivePath $active -ExpectedTarget $candidateInfo.Path

    $marker = [ordered]@{
        schema_version = 1
        service = $spec.Service
        revision = $candidateInfo.Revision
        published_at = (Get-Date).ToUniversalTime().ToString('o')
        previous_target = $entryTarget
    }
    $markerPath = Join-Path $candidateInfo.Path 'PUBLISHED.json'
    $markerTemporary = "$markerPath.tmp"
    $marker | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $markerTemporary -Encoding UTF8
    Move-Item -LiteralPath $markerTemporary -Destination $markerPath -Force
    Complete-ServiceJunctionSwitch -ActivePath $active
    $runtimeMutationStarted = $false

    try {
        Invoke-SecondaryReleaseRetention -ReleasesRoot $releases -Spec $spec `
            -ProtectedTargets @((Get-JunctionTarget $active), $entryTarget) -KeepReleases $KeepReleases
    }
    catch {
        Write-Warning 'Secondary release published, but retention was skipped after a safety check failed.'
    }
}
catch {
    $publishFailure = $_
    $recoveryFailure = $null
    if ($runtimeMutationStarted) {
        try {
            if (-not $stopCompleted -and -not $junctionMutationStarted -and $entryTarget) {
                Start-SecondaryRuntime -Spec $spec -ActivePath $active -ExpectedTarget $entryTarget
            }
            elseif ($stopCompleted -or $junctionMutationStarted) {
                Restore-SecondaryEntryRelease -Spec $spec -ActivePath $active `
                    -ReleasesRoot $releases -EntryTarget $entryTarget
            }
        }
        catch { $recoveryFailure = $_ }
    }
    if ($recoveryFailure) {
        throw "Secondary release failed and automatic rollback also failed: $($recoveryFailure.Exception.Message)"
    }
    throw $publishFailure
}
finally {
    Remove-OwnedSecondaryReleaseTransactionLease -LeaseOwner $leaseOwner
    if ($mutex) { Exit-ReleaseMutex -Mutex $mutex }
}

[ordered]@{
    status = 'published'
    service = $Service
    active_target = Get-JunctionTarget (Join-Path (Resolve-AbsolutePath $ServicesRoot) $candidateInfo.Spec.ActiveName)
    previous_target = $entryTarget
    revision = $candidateInfo.Revision
} | ConvertTo-Json -Compress
