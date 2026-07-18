Set-StrictMode -Version Latest

function Resolve-AbsolutePath([string]$Path) {
    return [IO.Path]::GetFullPath($Path).TrimEnd('\')
}

function Invoke-NativeLogged {
    param(
        [Parameter(Mandatory = $true)][scriptblock]$Command,
        [Parameter(Mandatory = $true)][string]$FailureMessage
    )
    # Native stdout must go to the host, not to the success stream consumed by
    # `$candidate = & prepare-release.ps1`. Keep stderr native on PS 5.1.
    & $Command | Out-Host
    if ($LASTEXITCODE -ne 0) { throw $FailureMessage }
}

function Assert-PathWithin([string]$Path, [string]$Parent, [switch]$AllowParent) {
    $resolvedPath = Resolve-AbsolutePath $Path
    $resolvedParent = Resolve-AbsolutePath $Parent
    if (($AllowParent -and $resolvedPath -eq $resolvedParent) -or
        $resolvedPath.StartsWith("$resolvedParent\", [StringComparison]::OrdinalIgnoreCase)) {
        return $resolvedPath
    }
    throw 'Path escaped the approved root.'
}

function Assert-NoReparseAncestors([string]$Path) {
    $current = Resolve-AbsolutePath $Path
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Approved path contains a reparse-point ancestor.'
            }
        }
        $parent = Split-Path -Parent $current
        if (-not $parent -or $parent -eq $current) { break }
        $current = $parent
    }
}

function Assert-DirectReleaseChild([string]$Path, [string]$ReleasesRoot) {
    $resolved = Assert-PathWithin -Path $Path -Parent $ReleasesRoot
    if ((Resolve-AbsolutePath (Split-Path -Parent $resolved)) -ne (Resolve-AbsolutePath $ReleasesRoot) -or
        (Split-Path -Leaf $resolved) -notlike 'clipia-*') {
        throw 'Release must be a direct clipia-* child of the releases root.'
    }
    Assert-NoReparseAncestors -Path $resolved
    return $resolved
}

function Assert-PlainDirectory([string]$Path, [string]$Label = 'Directory') {
    if (-not (Test-Path -LiteralPath $Path -PathType Container)) { throw "$Label is missing." }
    Assert-NoReparseAncestors -Path $Path
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "$Label must not be a reparse point."
    }
}

function Assert-NoReparsePoints([string]$Root) {
    Assert-PlainDirectory -Path $Root -Label 'Release candidate'
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push((Resolve-AbsolutePath $Root))
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in @(Get-ChildItem -LiteralPath $directory -Force -ErrorAction Stop)) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Release candidate contains a reparse point.'
            }
            if ($item.PSIsContainer) { $pending.Push($item.FullName) }
        }
    }
}

function Assert-NoReleaseSecrets {
    param([string]$Root)
    $forbiddenNames = @(
        '.git', '.env', 'cookies.json', 'rclone.conf', 'tunnel.json',
        'always-on.config.psd1', 'always-on.private.psd1', '.npmrc', '.pypirc'
    )
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push((Resolve-AbsolutePath $Root))
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        foreach ($item in @(Get-ChildItem -LiteralPath $directory -Force -ErrorAction Stop)) {
            $name = [string]$item.Name
            $privateEnv = $name -like '.env.*' -and $name -notin @('.env.example', '.env.sample')
            $privatePem = $false
            if (-not $item.PSIsContainer -and $name -match '(?i)\.pem$') {
                try {
                    $pemText = [IO.File]::ReadAllText($item.FullName)
                    $privatePem = $pemText -match '(?i)-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----'
                }
                catch {
                    # Um PEM ilegivel nao deve atravessar o gate por ambiguidade.
                    $privatePem = $true
                }
            }
            $privateKey = $name -match '(?i)^(id_rsa|id_ed25519)' -or
                $name -match '(?i)\.(pfx|p12|key)$' -or $privatePem
            $credentialFile = $name -match '(?i)^(credentials?|service-account).*\.json$'
            if ($name -in $forbiddenNames -or $privateEnv -or $name -like 'cookies*.json' -or
                $privateKey -or $credentialFile) {
                throw 'Release candidate contains forbidden private runtime state.'
            }
            if ($item.PSIsContainer) { $pending.Push($item.FullName) }
        }
    }
}

function Get-JunctionTarget([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    $item = Get-Item -LiteralPath $Path -Force
    if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Active service path is not a junction.'
    }
    $target = @($item.Target)[0]
    if ([string]::IsNullOrWhiteSpace([string]$target)) { throw 'Active junction target is empty.' }
    return Resolve-AbsolutePath ([string]$target)
}

function Get-RecoverableJunctionTarget([string]$ActivePath) {
    $oldLink = "$(Resolve-AbsolutePath $ActivePath).codex-previous"
    if (Test-Path -LiteralPath $oldLink) { return Get-JunctionTarget $oldLink }
    return Get-JunctionTarget $ActivePath
}

function Remove-ValidatedReparsePoint {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [string]$RefusalMessage = 'Refusing to remove a non-reparse path.'
    )

    $absolute = Resolve-AbsolutePath $Path
    $item = Get-Item -LiteralPath $absolute -Force -ErrorAction Stop
    if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw $RefusalMessage
    }
    # Windows PowerShell 5.1 asks through ShouldContinue when Remove-Item sees
    # a junction to a non-empty directory, even with -Force/-Confirm:$false.
    # The .NET non-recursive delete removes only the reparse entry and never
    # traverses into its target.
    if ($item.PSIsContainer) { [IO.Directory]::Delete($absolute, $false) }
    else { [IO.File]::Delete($absolute) }
}

function Restore-PreviousServiceJunction([string]$ActivePath) {
    $active = Resolve-AbsolutePath $ActivePath
    $oldLink = "$active.codex-previous"
    if (-not (Test-Path -LiteralPath $oldLink)) { return $false }
    [void](Get-JunctionTarget $oldLink)
    if (Test-Path -LiteralPath $active) { Remove-ServiceJunction -ActivePath $active }
    Rename-Item -LiteralPath $oldLink -NewName ([IO.Path]::GetFileName($active))
    return $true
}

function Complete-ServiceJunctionSwitch([string]$ActivePath) {
    $oldLink = "$(Resolve-AbsolutePath $ActivePath).codex-previous"
    if (Test-Path -LiteralPath $oldLink) {
        [void](Get-JunctionTarget $oldLink)
        Remove-ServiceJunction -ActivePath $oldLink
    }
}

function Remove-ServiceJunction([string]$ActivePath) {
    if (-not (Test-Path -LiteralPath $ActivePath)) { return }
    Remove-ValidatedReparsePoint -Path $ActivePath `
        -RefusalMessage 'Refusing to remove a non-junction active path.'
}

function Remove-SafeReleaseTree {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ReleasesRoot
    )
    $root = Assert-DirectReleaseChild -Path $Path -ReleasesRoot $ReleasesRoot
    if (-not (Test-Path -LiteralPath $root)) { return }
    $rootItem = Get-Item -LiteralPath $root -Force
    if ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Refusing to recursively remove a release reparse point.'
    }
    $pending = [Collections.Generic.Stack[string]]::new()
    $directories = [Collections.Generic.List[string]]::new()
    $pending.Push($root)
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        $directories.Add($directory)
        foreach ($item in @(Get-ChildItem -LiteralPath $directory -Force -ErrorAction Stop)) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                Remove-ValidatedReparsePoint -Path $item.FullName
            }
            elseif ($item.PSIsContainer) { $pending.Push($item.FullName) }
            else { Remove-Item -LiteralPath $item.FullName -Force }
        }
    }
    for ($index = $directories.Count - 1; $index -ge 0; $index--) {
        Remove-Item -LiteralPath $directories[$index] -Force
    }
}

function Switch-ServiceJunction {
    [CmdletBinding(SupportsShouldProcess = $true)]
    param(
        [Parameter(Mandatory = $true)][string]$ActivePath,
        [Parameter(Mandatory = $true)][string]$TargetPath,
        [Parameter(Mandatory = $true)][string]$ReleasesRoot
    )

    $active = Resolve-AbsolutePath $ActivePath
    $target = Assert-DirectReleaseChild -Path $TargetPath -ReleasesRoot $ReleasesRoot
    Assert-PlainDirectory -Path $target -Label 'Release target'
    $previousTarget = Get-JunctionTarget $active
    $nextLink = "$active.codex-next"
    $oldLink = "$active.codex-previous"

    foreach ($temporaryLink in @($nextLink)) {
        if (Test-Path -LiteralPath $temporaryLink) {
            Remove-ValidatedReparsePoint -Path $temporaryLink `
                -RefusalMessage 'Refusing to remove a non-junction temporary path.'
        }
    }
    if (Test-Path -LiteralPath $oldLink) {
        throw 'An interrupted junction switch must be restored before starting another cutover.'
    }

    if ($PSCmdlet.ShouldProcess($active, "Switch service junction to $target")) {
        New-Item -ItemType Junction -Path $nextLink -Target $target | Out-Null
        try {
            if (Test-Path -LiteralPath $active) {
                Rename-Item -LiteralPath $active -NewName ([IO.Path]::GetFileName($oldLink))
            }
            Rename-Item -LiteralPath $nextLink -NewName ([IO.Path]::GetFileName($active))
        }
        catch {
            if (-not (Test-Path -LiteralPath $active) -and (Test-Path -LiteralPath $oldLink)) {
                Rename-Item -LiteralPath $oldLink -NewName ([IO.Path]::GetFileName($active))
            }
            throw
        }
        # Preserve the previous junction as a durable crash-recovery pointer.
        # The caller removes it only after every smoke and PUBLISHED.json pass.
    }
    return $previousTarget
}

function Enter-ReleaseMutex {
    param(
        [string]$Name = 'Global\ClipiaAlwaysOn.ReleaseTransaction',
        [int]$TimeoutSeconds = 5
    )
    $created = $false
    $mutex = [Threading.Mutex]::new($false, $Name, [ref]$created)
    $acquired = $false
    try {
        try { $acquired = $mutex.WaitOne([TimeSpan]::FromSeconds($TimeoutSeconds)) }
        catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) { throw 'Another release transaction is already running.' }
        return $mutex
    }
    catch {
        $mutex.Dispose()
        throw
    }
}

function Exit-ReleaseMutex([Threading.Mutex]$Mutex) {
    if ($null -eq $Mutex) { return }
    try { $Mutex.ReleaseMutex() } finally { $Mutex.Dispose() }
}

function Assert-ServiceTasksExist {
    param([Parameter(Mandatory = $true)][string[]]$TaskNames)
    $missing = @()
    foreach ($taskName in $TaskNames) {
        if (-not (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue)) {
            $missing += $taskName
        }
    }
    if ($missing.Count -gt 0) { throw 'Required scheduled task preflight failed.' }
}

function Set-ServiceTasksState {
    param(
        [Parameter(Mandatory = $true)][string[]]$TaskNames,
        [Parameter(Mandatory = $true)][ValidateSet('Start', 'Stop')][string]$State
    )
    Assert-ServiceTasksExist -TaskNames $TaskNames
    foreach ($taskName in $TaskNames) {
        if ($State -eq 'Stop') { Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue }
        else { Start-ScheduledTask -TaskName $taskName }
    }
}

function Assert-ServiceTasksIdle {
    param([Parameter(Mandatory = $true)][string[]]$TaskNames)
    Assert-ServiceTasksExist -TaskNames $TaskNames
    foreach ($taskName in $TaskNames) {
        $task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
        if ([string]$task.State -eq 'Running') {
            throw 'Maintenance task is running; release postponed.'
        }
    }
}

function Suspend-ServiceTaskTriggers {
    param([Parameter(Mandatory = $true)][string[]]$TaskNames)
    Assert-ServiceTasksExist -TaskNames $TaskNames
    $resume = @()
    try {
        foreach ($taskName in $TaskNames) {
            $task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
            if ([string]$task.State -ne 'Disabled') {
                Disable-ScheduledTask -TaskName $taskName -ErrorAction Stop | Out-Null
                $resume += $taskName
            }
        }
        Assert-ServiceTasksIdle -TaskNames $TaskNames
        return @($resume)
    }
    catch {
        foreach ($taskName in $resume) {
            Enable-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Out-Null
        }
        throw
    }
}

function Resume-ServiceTaskTriggers([string[]]$TaskNames) {
    foreach ($taskName in @($TaskNames)) {
        try { Enable-ScheduledTask -TaskName $taskName -ErrorAction Stop | Out-Null }
        catch { Write-Warning 'A maintenance task could not be re-enabled; operator action is required.' }
    }
}

function Get-ClipiaListenerSpecs {
    param(
        [Parameter(Mandatory = $true)][string]$ExpectedRoot,
        [switch]$AllowLegacyFrontend
    )

    $root = Resolve-AbsolutePath $ExpectedRoot
    $pythonPattern = [Regex]::Escape((Join-Path $root '.venv312\Scripts\python.exe'))
    $frontendPattern = [Regex]::Escape((Join-Path $root 'frontend'))
    $standaloneFrontendPattern = $frontendPattern + '[\\/].*?[\\/]standalone[\\/]server\.js(?:"|\s|$)'
    $frontendCommandPattern = $standaloneFrontendPattern
    if ($AllowLegacyFrontend) {
        # One-time bootstrap/rollback compatibility for the captured pre-release
        # Next CLI runtime. The executable must still live below ExpectedRoot;
        # arbitrary `next start` listeners remain untrusted.
        $legacyFrontendPattern = $frontendPattern +
            '[\\/]+node_modules[\\/]+(?:\.bin[\\/]+\.\.[\\/]+next|next)[\\/]+dist[\\/]+bin[\\/]+next(?:"|\s).*?\bstart\b.*?(?:-p|--port)(?:=|\s+)3003\b'
        $frontendCommandPattern = '(?:' + $standaloneFrontendPattern + '|' + $legacyFrontendPattern + ')'
    }
    return @(
        [pscustomobject]@{
            Port = 8005
            Label = 'Clipia API'
            CommandPattern = '(?i)' + $pythonPattern + '(?:"|\s).*?-m\s+uvicorn\s+app\.main:app\b.*?--port(?:=|\s+)8005\b'
        },
        [pscustomobject]@{
            Port = 3003
            Label = 'Clipia frontend'
            CommandPattern = '(?i)' + $frontendCommandPattern
        },
        [pscustomobject]@{
            Port = 8090
            Label = 'Clipia ops companion'
            CommandPattern = '(?i)' + $pythonPattern + '(?:"|\s).*?-m\s+scripts\.notebook\.ops_companion(?:\s|$)'
        }
    )
}

function Get-ClipiaListenerProcessIds {
    param(
        [Parameter(Mandatory = $true)][string]$ExpectedRoot,
        [switch]$RequireAll,
        [switch]$AllowLegacyFrontend
    )

    $processIds = [Collections.Generic.HashSet[int]]::new()
    foreach ($listener in @(Get-ClipiaListenerSpecs -ExpectedRoot $ExpectedRoot `
        -AllowLegacyFrontend:$AllowLegacyFrontend)) {
        $connections = @(Get-NetTCPConnection -LocalPort $listener.Port -State Listen -ErrorAction SilentlyContinue)
        if ($RequireAll -and $connections.Count -eq 0) {
            throw "$($listener.Label) listener is missing."
        }
        foreach ($connection in $connections) {
            if (-not (Test-ProcessTreeCommandPattern -ProcessId ([int]$connection.OwningProcess) `
                -CommandPattern ([string]$listener.CommandPattern))) {
                throw "Port $($listener.Port) is owned by an unexpected process; refusing to trust or terminate it."
            }
            [void]$processIds.Add([int]$connection.OwningProcess)
        }
    }
    return @($processIds)
}

function Test-ProcessTreeCommandPattern {
    param(
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][string]$CommandPattern,
        [ValidateRange(1, 8)][int]$MaxDepth = 5
    )

    $currentId = $ProcessId
    $visited = [Collections.Generic.HashSet[int]]::new()
    foreach ($depth in 0..($MaxDepth - 1)) {
        if ($currentId -le 0 -or -not $visited.Add($currentId)) { return $false }
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $currentId" -ErrorAction SilentlyContinue
        if (-not $process) { return $false }
        if (-not [string]::IsNullOrWhiteSpace([string]$process.CommandLine) -and
            [string]$process.CommandLine -match $CommandPattern) {
            return $true
        }
        $currentId = [int]$process.ParentProcessId
    }
    return $false
}

function Stop-ClipiaRuntimeProcesses {
    param(
        [Parameter(Mandatory = $true)][string]$ExpectedRoot,
        [switch]$AllowLegacyFrontend
    )

    # Encerra apenas listeners e processos Celery inequivocamente do Clipia.
    $processIds = [Collections.Generic.HashSet[int]]::new()
    foreach ($processId in @(Get-ClipiaListenerProcessIds -ExpectedRoot $ExpectedRoot `
        -AllowLegacyFrontend:$AllowLegacyFrontend)) {
        [void]$processIds.Add([int]$processId)
    }
    $rootPattern = [Regex]::Escape((Resolve-AbsolutePath $ExpectedRoot))
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and $_.CommandLine -match $rootPattern -and
            $_.CommandLine -match '(?i)app\.worker\.celery_app' -and (
                $_.CommandLine -match '(?i)\bbeat\b' -or
                $_.CommandLine -match '(?i)(?:^|[=,\s])(control|dispatch|render\.notebook)(?:$|[,\s])'
            )
        } |
        ForEach-Object { [void]$processIds.Add([int]$_.ProcessId) }

    foreach ($processId in $processIds) {
        Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
    }
    if ($processIds.Count -gt 0) { Start-Sleep -Seconds 2 }
}

function Wait-CeleryBeatContract([int]$TimeoutSeconds = 45) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $beat = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object {
                $_.CommandLine -and
                $_.CommandLine -match '(?i)app\.worker\.celery_app' -and
                $_.CommandLine -match '(?i)\bbeat\b'
            } | Select-Object -First 1
        if ($beat) { return }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    throw 'Celery Beat did not become ready.'
}

function Wait-HttpContract {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [string]$ExpectedStatusValue,
        [string]$ExpectedRevision,
        [int]$TimeoutSeconds = 90
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 8
            if ($response.StatusCode -eq 200) {
                if (-not $ExpectedStatusValue -and -not $ExpectedRevision) { return }
                $payload = $response.Content | ConvertFrom-Json
                $statusMatches = -not $ExpectedStatusValue -or $payload.status -eq $ExpectedStatusValue
                $revisionMatches = -not $ExpectedRevision -or $payload.git_sha -eq $ExpectedRevision
                if ($statusMatches -and $revisionMatches) { return }
            }
        }
        catch { }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    throw 'HTTP contract did not become ready.'
}

function Get-ReleaseRevision([string]$ReleaseRoot) {
    $revisionPath = Join-Path $ReleaseRoot 'DEPLOY_REVISION'
    if (-not (Test-Path -LiteralPath $revisionPath -PathType Leaf)) { return $null }
    $revision = (Get-Content -LiteralPath $revisionPath -Raw).Trim()
    if ($revision -notmatch '^[0-9a-f]{7,40}$') { return $null }
    return $revision
}

function Get-ReleaseContentFiles([string]$ReleaseRoot) {
    return @(Get-ChildItem -LiteralPath $ReleaseRoot -File -Force -Recurse -ErrorAction Stop |
        Where-Object { $_.Name -notin @('RELEASE-MANIFEST.json', 'PUBLISHED.json', 'PUBLISHED.json.tmp') } |
        Sort-Object FullName)
}

function Assert-ReleaseCandidate {
    param(
        [Parameter(Mandatory = $true)][string]$CandidateRoot,
        [Parameter(Mandatory = $true)][string]$ReleasesRoot,
        [switch]$RequirePublished
    )
    $candidate = Assert-DirectReleaseChild -Path $CandidateRoot -ReleasesRoot $ReleasesRoot
    Assert-NoReparsePoints -Root $candidate
    Assert-NoReleaseSecrets -Root $candidate

    foreach ($required in @(
        'SOURCE_REVISION', 'DEPLOY_REVISION', 'RELEASE-MANIFEST.json', '.venv312\Scripts\python.exe',
        'frontend\.next\BUILD_ID', 'frontend\.next\standalone\server.js'
    )) {
        if (-not (Test-Path -LiteralPath (Join-Path $candidate $required) -PathType Leaf)) {
            throw 'Candidate release is incomplete.'
        }
    }

    try { $manifest = Get-Content -LiteralPath (Join-Path $candidate 'RELEASE-MANIFEST.json') -Raw | ConvertFrom-Json }
    catch { throw 'Release manifest is invalid.' }
    $revision = Get-ReleaseRevision -ReleaseRoot $candidate
    if (-not $revision -or [string]$manifest.revision -ne $revision) {
        throw 'Release revision does not match its manifest.'
    }
    $sourceRevision = (Get-Content -LiteralPath (Join-Path $candidate 'SOURCE_REVISION') -Raw).Trim()
    if ($sourceRevision -ne $revision) { throw 'Source archive revision does not match the release revision.' }
    if ([string]$manifest.database_rollback_mode -ne 'forward-compatible') {
        throw 'Release does not declare the required forward-compatible database contract.'
    }
    if ($null -eq $manifest.critical_files -or @($manifest.critical_files).Count -eq 0) {
        throw 'Release manifest has no critical file hashes.'
    }
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($entry in @($manifest.critical_files)) {
        $relative = [string]$entry.path
        $expected = [string]$entry.sha256
        if ([string]::IsNullOrWhiteSpace($relative) -or [IO.Path]::IsPathRooted($relative)) {
            throw 'Release manifest contains an invalid critical path.'
        }
        $criticalPath = Assert-PathWithin -Path (Join-Path $candidate $relative) -Parent $candidate
        if (-not $seen.Add($criticalPath)) { throw 'Release manifest contains duplicate critical paths.' }
        if (-not (Test-Path -LiteralPath $criticalPath -PathType Leaf)) { throw 'Critical release file is missing.' }
        if ($expected -notmatch '^[0-9A-Fa-f]{64}$') { throw 'Critical release hash is invalid.' }
        $actual = (Get-FileHash -LiteralPath $criticalPath -Algorithm SHA256).Hash
        if ($actual -ne $expected) { throw 'Critical release hash verification failed.' }
    }
    $contentFiles = @(Get-ReleaseContentFiles -ReleaseRoot $candidate)
    if ($seen.Count -ne $contentFiles.Count) {
        throw 'Release manifest does not cover the complete candidate tree.'
    }
    foreach ($file in $contentFiles) {
        if (-not $seen.Contains((Resolve-AbsolutePath $file.FullName))) {
            throw 'Release manifest does not cover the complete candidate tree.'
        }
    }

    if ($RequirePublished) {
        $publishedPath = Join-Path $candidate 'PUBLISHED.json'
        if (-not (Test-Path -LiteralPath $publishedPath -PathType Leaf)) {
            throw 'Rollback target was never published successfully.'
        }
        try { $published = Get-Content -LiteralPath $publishedPath -Raw | ConvertFrom-Json }
        catch { throw 'Published release marker is invalid.' }
        if ([string]$published.revision -ne $revision -or [string]::IsNullOrWhiteSpace([string]$published.published_at)) {
            throw 'Published release marker does not match the candidate.'
        }
    }
    return [pscustomobject]@{ Path = $candidate; Revision = $revision; Manifest = $manifest }
}

function Import-ReleaseMigrationEnvironment {
    param(
        [Parameter(Mandatory = $true)][string]$SecretsPath,
        [Parameter(Mandatory = $true)][string]$ServicesRoot
    )
    $resolvedSecrets = (Resolve-Path -LiteralPath $SecretsPath -ErrorAction Stop).Path
    Assert-NoReparseAncestors -Path $resolvedSecrets
    $secretItem = Get-Item -LiteralPath $resolvedSecrets -Force
    if ($secretItem.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Secrets file must not be a reparse point.' }
    $services = Resolve-AbsolutePath $ServicesRoot
    $resolvedSecretPath = Resolve-AbsolutePath $resolvedSecrets
    if ($resolvedSecretPath -eq $services -or
        $resolvedSecretPath.StartsWith("$services\", [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Secrets file must stay outside the services tree.'
    }
    $config = Import-PowerShellDataFile -LiteralPath $resolvedSecretPath
    $environmentMap = if ($config -is [Collections.IDictionary] -and $config.Contains('Environment') -and
        $config['Environment'] -is [Collections.IDictionary]) { $config['Environment'] } else { @{} }
    $taskEnvironment = if ($config -is [Collections.IDictionary] -and $config.Contains('TaskEnvironment') -and
        $config['TaskEnvironment'] -is [Collections.IDictionary]) { $config['TaskEnvironment'] } else { @{} }
    $apiEnvironment = if ($taskEnvironment.Contains('Clipia-API') -and
        $taskEnvironment['Clipia-API'] -is [Collections.IDictionary]) {
        $taskEnvironment['Clipia-API']
    } else { @{} }
    $allowed = @(
        'DATABASE_URL', 'DB_POOL_SIZE', 'DB_MAX_OVERFLOW',
        'DB_POOL_TIMEOUT_SECONDS', 'PYTHONDONTWRITEBYTECODE'
    )
    $saved = @{}
    try {
        foreach ($key in $allowed) {
            $existing = Get-Item -Path "env:$key" -ErrorAction SilentlyContinue
            $saved[$key] = [pscustomobject]@{
                Exists = $null -ne $existing
                Value = if ($existing) { $existing.Value } else { $null }
            }
            Remove-Item -Path "env:$key" -ErrorAction SilentlyContinue
            $value = $null
            if ($environmentMap.Contains($key)) { $value = $environmentMap[$key] }
            if ($apiEnvironment.Contains($key)) { $value = $apiEnvironment[$key] }
            if (-not [string]::IsNullOrWhiteSpace([string]$value)) {
                Set-Item -Path "env:$key" -Value ([string]$value)
            }
        }
        if ([string]::IsNullOrWhiteSpace([string]$env:DATABASE_URL) -or
            $env:DATABASE_URL -match '(?i)CHANGE_ME|placeholder') {
            throw 'Migration DATABASE_URL is missing or still a placeholder.'
        }
        return $saved
    }
    catch {
        Restore-ReleaseMigrationEnvironment -Saved $saved
        throw
    }
}

function Restore-ReleaseMigrationEnvironment([hashtable]$Saved) {
    foreach ($entry in $Saved.GetEnumerator()) {
        if ($entry.Value.Exists) { Set-Item -Path "env:$($entry.Key)" -Value $entry.Value.Value }
        else { Remove-Item -Path "env:$($entry.Key)" -ErrorAction SilentlyContinue }
    }
}

function Start-ClipiaReleaseRuntime {
    param(
        [Parameter(Mandatory = $true)][string]$TaskPrefix,
        [Parameter(Mandatory = $true)][string]$ActiveRoot,
        [string]$ExpectedRevision
    )
    Set-ServiceTasksState -TaskNames @(
        "$TaskPrefix-Clipia-Beat", "$TaskPrefix-Clipia-Control", "$TaskPrefix-Clipia-Dispatch",
        "$TaskPrefix-Clipia-RenderNotebook"
    ) -State Start
    Wait-CeleryBeatContract -TimeoutSeconds 45
    Set-ServiceTasksState -TaskNames @(
        "$TaskPrefix-Clipia-API", "$TaskPrefix-Clipia-Frontend", "$TaskPrefix-Ops-Companion"
    ) -State Start
    Wait-HttpContract -Url 'http://127.0.0.1:8005/health/deep' -ExpectedStatusValue 'healthy' `
        -ExpectedRevision $ExpectedRevision -TimeoutSeconds 120
    Wait-HttpContract -Url 'http://127.0.0.1:3003/' -TimeoutSeconds 120
    Wait-HttpContract -Url 'http://127.0.0.1:8090/health/disk' -ExpectedStatusValue 'healthy' -TimeoutSeconds 60
    [void](Get-ClipiaListenerProcessIds -ExpectedRoot $ActiveRoot -RequireAll)
}

function Start-LegacyClipiaRuntime {
    param(
        [Parameter(Mandatory = $true)][string]$TaskPrefix,
        [Parameter(Mandatory = $true)][string]$ActiveRoot,
        [Parameter(Mandatory = $true)][string]$ExpectedTarget
    )

    if ((Get-JunctionTarget $ActiveRoot) -ne (Resolve-AbsolutePath $ExpectedTarget)) {
        throw 'Legacy rollback target is not the captured active junction target.'
    }
    # Emergency-only path for the release captured before Beat and release
    # markers existed. It never selects an arbitrary unverified directory.
    Set-ServiceTasksState -TaskNames @(
        "$TaskPrefix-Clipia-Control", "$TaskPrefix-Clipia-RenderNotebook"
    ) -State Start
    Set-ServiceTasksState -TaskNames @(
        "$TaskPrefix-Clipia-API", "$TaskPrefix-Clipia-Frontend", "$TaskPrefix-Ops-Companion"
    ) -State Start
    Wait-HttpContract -Url 'http://127.0.0.1:8005/health' -TimeoutSeconds 120
    Wait-HttpContract -Url 'http://127.0.0.1:3003/' -TimeoutSeconds 120
    Wait-HttpContract -Url 'http://127.0.0.1:8090/health/disk' -ExpectedStatusValue 'healthy' -TimeoutSeconds 60
    [void](Get-ClipiaListenerProcessIds -ExpectedRoot $ActiveRoot -RequireAll -AllowLegacyFrontend)
}

function Stop-ClipiaReleaseRuntime {
    param(
        [Parameter(Mandatory = $true)][string[]]$TaskNames,
        [Parameter(Mandatory = $true)][string]$ActiveRoot,
        [switch]$AllowLegacyFrontend
    )
    # Validate ownership before task mutation, then again after the launchers
    # stop, matching the secondary publisher's listener-replacement defense.
    [void](Get-ClipiaListenerProcessIds -ExpectedRoot $ActiveRoot `
        -AllowLegacyFrontend:$AllowLegacyFrontend)
    Set-ServiceTasksState -TaskNames $TaskNames -State Stop
    Start-Sleep -Seconds 3
    Stop-ClipiaRuntimeProcesses -ExpectedRoot $ActiveRoot -AllowLegacyFrontend:$AllowLegacyFrontend

    $deadline = (Get-Date).AddSeconds(15)
    do {
        $busy = @(Get-ClipiaListenerSpecs -ExpectedRoot $ActiveRoot `
            -AllowLegacyFrontend:$AllowLegacyFrontend | Where-Object {
            Get-NetTCPConnection -LocalPort $_.Port -State Listen -ErrorAction SilentlyContinue
        })
        if ($busy.Count -eq 0) { return }
        Start-Sleep -Seconds 1
    } while ((Get-Date) -lt $deadline)
    throw 'Clipia listeners did not stop within the safety timeout.'
}

function Invoke-ReleaseRetention {
    param(
        [Parameter(Mandatory = $true)][string]$ReleasesRoot,
        [Parameter(Mandatory = $true)][string[]]$ProtectedTargets,
        [Parameter(Mandatory = $true)][int]$KeepReleases
    )
    $protected = @($ProtectedTargets | Where-Object { $_ } |
        ForEach-Object { Resolve-AbsolutePath $_ } | Select-Object -Unique)
    $additionalToKeep = [Math]::Max(0, $KeepReleases - $protected.Count)
    $eligible = @()
    foreach ($directory in @(Get-ChildItem -LiteralPath $ReleasesRoot -Directory -Force)) {
        $path = Resolve-AbsolutePath $directory.FullName
        if ($path -in $protected -or $directory.Name -notlike 'clipia-*') { continue }
        if ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        if (-not (Test-Path -LiteralPath (Join-Path $path 'PUBLISHED.json') -PathType Leaf)) { continue }
        try {
            [void](Assert-ReleaseCandidate -CandidateRoot $path -ReleasesRoot $ReleasesRoot -RequirePublished)
            $eligible += $directory
        }
        catch {
            # Invalid or unverified trees stay quarantined for manual inspection.
            continue
        }
    }
    $oldReleases = @($eligible | Sort-Object {
        (Get-Item -LiteralPath (Join-Path $_.FullName 'PUBLISHED.json')).LastWriteTimeUtc
    } -Descending | Select-Object -Skip $additionalToKeep)
    foreach ($oldRelease in $oldReleases) {
        if ($oldRelease.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'Refusing to prune a release junction.'
        }
        Remove-SafeReleaseTree -Path $oldRelease.FullName -ReleasesRoot $ReleasesRoot
    }
}
