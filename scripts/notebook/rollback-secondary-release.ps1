[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('StatusPage', 'Traco')]
    [string]$Service,
    [Parameter(Mandatory = $true)][string]$TargetRelease,
    [string]$ServicesRoot = 'C:\Services',
    [string]$TaskPrefix = 'AlwaysOn'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'secondary-release-common.ps1')

$mutex = $null
$entryTarget = $null
$runtimeMutationStarted = $false
$stopCompleted = $false
$junctionMutationStarted = $false
$targetInfo = $null
$leaseOwner = $null

try {
    $mutex = Enter-ReleaseMutex
    $services = Resolve-AbsolutePath $ServicesRoot
    $releases = Assert-PathWithin -Path (Join-Path $services 'releases') -Parent $services
    Assert-PlainDirectory -Path $releases -Label 'Releases root'
    $targetInfo = Assert-SecondaryReleaseCandidate -CandidateRoot $TargetRelease `
        -ReleasesRoot $releases -Service $Service -TaskPrefix $TaskPrefix -RequirePublished
    $spec = $targetInfo.Spec
    $active = Assert-PathWithin -Path (Join-Path $services $spec.ActiveName) -Parent $services

    Assert-ServiceTasksExist -TaskNames @($spec.TaskName)
    $entryTarget = Get-RecoverableJunctionTarget $active
    if ($entryTarget) {
        $entryTarget = Assert-PathWithin -Path $entryTarget -Parent $releases
        Assert-PlainDirectory -Path $entryTarget -Label 'Current secondary release target'
    }
    if ($entryTarget -eq $targetInfo.Path) {
        [ordered]@{
            status = 'already-active'
            service = $Service
            active_target = $entryTarget
            revision = $targetInfo.Revision
        } | ConvertTo-Json -Compress
        return
    }

    if (-not $PSCmdlet.ShouldProcess($active, "Roll back $Service to revision $($targetInfo.Revision)")) {
        [ordered]@{
            status = 'what-if'
            service = $Service
            active_target = $targetInfo.Path
            previous_target = $entryTarget
            revision = $targetInfo.Revision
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
    [void](Switch-ServiceJunction -ActivePath $active -TargetPath $targetInfo.Path `
        -ReleasesRoot $releases -Confirm:$false)
    Start-SecondaryRuntime -Spec $spec -ActivePath $active -ExpectedTarget $targetInfo.Path
    Complete-ServiceJunctionSwitch -ActivePath $active
    $runtimeMutationStarted = $false
}
catch {
    $rollbackFailure = $_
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
        throw "Secondary rollback failed and restoring the entry release also failed: $($recoveryFailure.Exception.Message)"
    }
    throw $rollbackFailure
}
finally {
    Remove-OwnedSecondaryReleaseTransactionLease -LeaseOwner $leaseOwner
    if ($mutex) { Exit-ReleaseMutex -Mutex $mutex }
}

[ordered]@{
    status = 'rolled-back'
    service = $Service
    active_target = Get-JunctionTarget (Join-Path (Resolve-AbsolutePath $ServicesRoot) $targetInfo.Spec.ActiveName)
    previous_target = $entryTarget
    revision = $targetInfo.Revision
} | ConvertTo-Json -Compress
