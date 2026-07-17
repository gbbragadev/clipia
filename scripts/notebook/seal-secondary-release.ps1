[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'Medium')]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('StatusPage', 'Traco')]
    [string]$Service,
    [Parameter(Mandatory = $true)][string]$CandidateRoot,
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[0-9a-fA-F]{7,40}$')]
    [string]$Revision,
    [string]$ServicesRoot = 'C:\Services',
    [string]$TaskPrefix = 'AlwaysOn'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'secondary-release-common.ps1')

$mutex = $null
$manifestTemporary = $null
try {
    $mutex = Enter-ReleaseMutex
    $services = Resolve-AbsolutePath $ServicesRoot
    $releases = Assert-PathWithin -Path (Join-Path $services 'releases') -Parent $services
    Assert-PlainDirectory -Path $releases -Label 'Releases root'
    $spec = Get-SecondaryServiceSpec -Service $Service -TaskPrefix $TaskPrefix
    $candidate = Assert-PathWithin -Path $CandidateRoot -Parent $releases
    if ((Resolve-AbsolutePath (Split-Path -Parent $candidate)) -ne (Resolve-AbsolutePath $releases) -or
        -not (Split-Path -Leaf $candidate).StartsWith($spec.CandidatePrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Candidate must be a direct $($spec.CandidatePrefix)* child of the releases root."
    }
    Assert-NoReparsePoints -Root $candidate
    Assert-NoReleaseSecrets -Root $candidate

    if (Test-Path -LiteralPath (Join-Path $candidate 'PUBLISHED.json') -PathType Leaf) {
        throw 'A published secondary release is immutable and cannot be resealed.'
    }
    $activePath = Assert-PathWithin -Path (Join-Path $services $spec.ActiveName) -Parent $services
    if ((Get-JunctionTarget $activePath) -eq $candidate) {
        throw 'The active secondary release is immutable and cannot be resealed.'
    }
    foreach ($required in @('SOURCE_REVISION') + $spec.RequiredFiles) {
        if (-not (Test-Path -LiteralPath (Join-Path $candidate $required) -PathType Leaf)) {
            throw 'Secondary release candidate is incomplete.'
        }
    }

    $normalizedRevision = $Revision.ToLowerInvariant()
    $sourceRevision = (Get-Content -LiteralPath (Join-Path $candidate 'SOURCE_REVISION') -Raw).Trim()
    if ($sourceRevision -ne $normalizedRevision) {
        throw 'SOURCE_REVISION does not match the revision being sealed.'
    }
    if (-not $PSCmdlet.ShouldProcess($candidate, "Seal $Service revision $normalizedRevision")) {
        [ordered]@{
            status = 'what-if'
            service = $Service
            candidate = $candidate
            revision = $normalizedRevision
        } | ConvertTo-Json -Compress
        return
    }

    Set-Content -LiteralPath (Join-Path $candidate 'DEPLOY_REVISION') `
        -Value $normalizedRevision -Encoding ASCII -NoNewline

    $criticalFiles = @()
    foreach ($file in @(Get-SecondaryReleaseContentFiles -ReleaseRoot $candidate)) {
        $relative = $file.FullName.Substring($candidate.Length).TrimStart('\')
        $criticalFiles += [ordered]@{
            path = $relative
            sha256 = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        }
    }
    $manifest = [ordered]@{
        schema_version = 1
        service = $spec.Service
        revision = $normalizedRevision
        created_at = (Get-Date).ToUniversalTime().ToString('o')
        critical_files = $criticalFiles
    }
    $manifestTemporary = Join-Path $releases ('.secondary-manifest-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    $manifest | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $manifestTemporary -Encoding UTF8
    Move-Item -LiteralPath $manifestTemporary `
        -Destination (Join-Path $candidate 'RELEASE-MANIFEST.json') -Force
    $manifestTemporary = $null

    [void](Assert-SecondaryReleaseCandidate -CandidateRoot $candidate -ReleasesRoot $releases `
        -Service $Service -TaskPrefix $TaskPrefix)
}
finally {
    if ($manifestTemporary -and (Test-Path -LiteralPath $manifestTemporary)) {
        Remove-Item -LiteralPath $manifestTemporary -Force -ErrorAction SilentlyContinue
    }
    if ($mutex) { Exit-ReleaseMutex -Mutex $mutex }
}

[ordered]@{
    status = 'sealed'
    service = $Service
    candidate = $candidate
    revision = $normalizedRevision
} | ConvertTo-Json -Compress
