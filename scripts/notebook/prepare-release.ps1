[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SourceArchive,
    [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{7,40}$')][string]$Revision,
    [string]$ReleasesRoot = 'C:\Services\releases',
    [string]$PythonExe = 'C:\Program Files\Python312\python.exe'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'release-common.ps1')
$archive = (Resolve-Path -LiteralPath $SourceArchive -ErrorAction Stop).Path
$archiveItem = Get-Item -LiteralPath $archive -Force
if ($archiveItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Source archive must not be a reparse point.'
}
if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) { throw 'Source archive is missing.' }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw 'Python 3.12 runtime is missing.' }

$releaseRoot = Resolve-AbsolutePath $ReleasesRoot
if (-not (Test-Path -LiteralPath $releaseRoot)) {
    if ($PSCmdlet.ShouldProcess($releaseRoot, 'Create release root')) {
        New-Item -ItemType Directory -Path $releaseRoot -Force | Out-Null
    }
}
if (-not $WhatIfPreference) { Assert-PlainDirectory -Path $releaseRoot -Label 'Releases root' }
$releaseName = 'clipia-{0}-{1}' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff'), $Revision.Substring(0, 7)
$candidate = Assert-PathWithin -Path (Join-Path $releaseRoot $releaseName) -Parent $releaseRoot
if (Test-Path -LiteralPath $candidate) { throw 'Candidate release already exists.' }

if ($PSCmdlet.ShouldProcess($candidate, 'Build isolated Clipia release')) {
    New-Item -ItemType Directory -Path $candidate | Out-Null
    try {
        Expand-Archive -LiteralPath $archive -DestinationPath $candidate
        Assert-NoReparsePoints -Root $candidate
        Assert-NoReleaseSecrets -Root $candidate
        $sourceRevisionPath = Join-Path $candidate 'SOURCE_REVISION'
        if (-not (Test-Path -LiteralPath $sourceRevisionPath -PathType Leaf) -or
            (Get-Content -LiteralPath $sourceRevisionPath -Raw).Trim() -ne $Revision) {
            throw 'Source archive revision marker is missing or does not match -Revision.'
        }
        Set-Content -LiteralPath (Join-Path $candidate 'DEPLOY_REVISION') `
            -Value $Revision -Encoding ascii -NoNewline

        Invoke-NativeLogged -FailureMessage 'Failed to create release virtualenv.' -Command {
            & $PythonExe -m venv (Join-Path $candidate '.venv312')
        }
        $candidatePython = Join-Path $candidate '.venv312\Scripts\python.exe'
        $runtimeLock = Join-Path $candidate 'requirements-runtime.lock'
        if (-not (Test-Path -LiteralPath $runtimeLock -PathType Leaf)) {
            throw 'Python runtime lock is missing.'
        }
        Invoke-NativeLogged -FailureMessage 'Failed to install locked Python dependencies.' -Command {
            & $candidatePython -m pip install --disable-pip-version-check --no-input -r $runtimeLock
        }
        Invoke-NativeLogged -FailureMessage 'Failed to install Clipia from the locked candidate.' -Command {
            & $candidatePython -m pip install --disable-pip-version-check --no-input --no-deps -e $candidate
        }

        $frontend = Join-Path $candidate 'frontend'
        Push-Location $frontend
        try {
            Invoke-NativeLogged -FailureMessage 'npm ci failed.' -Command { & npm.cmd ci }
            Invoke-NativeLogged -FailureMessage 'frontend build failed.' -Command { & npm.cmd run build }
        }
        finally { Pop-Location }

        # Build tools must not have introduced links or copied private runtime state.
        Assert-NoReparsePoints -Root $candidate
        Assert-NoReleaseSecrets -Root $candidate
        $contentFiles = @(Get-ReleaseContentFiles -ReleaseRoot $candidate)
        $manifest = [ordered]@{
            schema_version = 1
            revision = $Revision
            database_rollback_mode = 'forward-compatible'
            created_at = (Get-Date).ToUniversalTime().ToString('o')
            archive_sha256 = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
            python = (& $candidatePython --version 2>&1 | Out-String).Trim()
            node = (& node.exe --version | Out-String).Trim()
            critical_files = @($contentFiles | ForEach-Object {
                $relative = $_.FullName.Substring($candidate.Length + 1)
                [ordered]@{ path = $relative; sha256 = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash }
            })
        }
        $manifest | ConvertTo-Json -Depth 6 |
            Set-Content -LiteralPath (Join-Path $candidate 'RELEASE-MANIFEST.json') -Encoding UTF8
        [void](Assert-ReleaseCandidate -CandidateRoot $candidate -ReleasesRoot $releaseRoot)
        Write-Output $candidate
    }
    catch {
        if (Test-Path -LiteralPath $candidate) {
            Remove-SafeReleaseTree -Path $candidate -ReleasesRoot $releaseRoot
        }
        throw
    }
}
