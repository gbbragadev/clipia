param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Data', 'Clipia-API', 'Clipia-Control', 'Clipia-Dispatch', 'Clipia-Beat', 'Clipia-RenderNotebook', 'Clipia-Frontend', 'Traco-Stack', 'StatusPage', 'Ops-Companion', 'Cloudflared', 'Archive', 'Backup', 'RestoreDrill')]
    [string]$TaskName,
    [Parameter(Mandatory = $true)][string]$SecretsPath
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$unvalidatedSecrets = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $SecretsPath).Path)
$config = Import-PowerShellDataFile -LiteralPath $unvalidatedSecrets

function Set-EnvironmentMap {
    param([hashtable]$Map, [string[]]$Keys)
    if ($Map -isnot [hashtable]) { return }
    $selected = if ($Keys) { $Keys } else { @($Map.Keys) }
    foreach ($key in $selected) {
        if ($Map.ContainsKey($key) -and -not [string]::IsNullOrWhiteSpace([string]$Map[$key])) {
            Set-Item -Path "env:$key" -Value ([string]$Map[$key])
        }
    }
}

function Set-ConfiguredEnvironment {
    param([string[]]$Keys, [switch]$All)
    if ($All) {
        Set-EnvironmentMap -Map $config.Environment
    } else {
        Set-EnvironmentMap -Map $config.Environment -Keys $Keys
    }
}

function Set-TaskEnvironment {
    if ($config.TaskEnvironment -is [hashtable] -and $config.TaskEnvironment[$TaskName] -is [hashtable]) {
        Set-EnvironmentMap -Map $config.TaskEnvironment[$TaskName]
    }
}

function Set-ClipiaEnvironment {
    $nonClipiaKeys = @(
        'CLIPIA_DATABASE_URL', 'TU_DATABASE_URL', 'TRACO_DATABASE_URL', 'TRACO_WEB_DATABASE_URL',
        'DB_PATH', 'CONFIG_PATH', 'WEB_ORIGIN', 'CLIPIA_ORIGIN', 'TRACO_LANDING_ORIGIN',
        'TRACO_APP_ORIGIN', 'OPS_COMPANION_ORIGIN', 'KINDLE_ALLOWED_CIDRS',
        'EVOLUTION_API_URL', 'EVOLUTION_API_KEY', 'EVOLUTION_INSTANCE', 'WHATSAPP_TO',
        'ALERT_WHATSAPP_NUMBER', 'BACKUP_ROOT', 'RESTORE_RESULT_PATH',
        'RESTORE_POSTGRES_ADMIN_URL', 'DISK_RESERVE_BYTES', 'CLIPIA_RCLONE_CRYPT_REMOTE',
        'CLOUDFLARE_API_TOKEN'
    )
    $keys = @($config.Environment.Keys | Where-Object { $_ -notin $nonClipiaKeys })
    Set-EnvironmentMap -Map $config.Environment -Keys $keys
}

function Get-CurrentEnvironmentValue {
    param([Parameter(Mandatory = $true)][string]$Name)
    $item = Get-Item -Path "env:$Name" -ErrorAction SilentlyContinue
    return $(if ($item) { [string]$item.Value } else { '' })
}
$clipiaRoot = [string](Get-RequiredConfigValue -Config $config -Name 'ClipiaRoot')
$tracoRoot = [string](Get-RequiredConfigValue -Config $config -Name 'TracoRoot')
$statusRoot = [string](Get-RequiredConfigValue -Config $config -Name 'StatusPageRoot')
$runtimeDataRoot = [string](Get-RequiredConfigValue -Config $config -Name 'RuntimeDataRoot')
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $unvalidatedSecrets `
    -RepositoryRoots @($clipiaRoot, $tracoRoot, $statusRoot)
$servicesRoot = Split-Path -Parent ([IO.Path]::GetFullPath($clipiaRoot))
foreach ($configuredRoot in @($clipiaRoot, $tracoRoot, $statusRoot)) {
    [void](Assert-PathWithin -Path $configuredRoot -Root $servicesRoot -Label 'service code root')
}
$distro = if ($config.DistroName) { [string]$config.DistroName } else { 'ClipiaServices' }

function Assert-LiveReleaseTransactionLease {
    param(
        [Parameter(Mandatory = $true)][string]$ServicesRoot,
        [Parameter(Mandatory = $true)]
        [ValidateSet('Clipia', 'StatusPage', 'Traco')]
        [string]$ExpectedScope
    )

    $leasePath = Join-Path ([IO.Path]::GetFullPath($ServicesRoot)) '.always-on-release-transaction.json'
    if (-not (Test-Path -LiteralPath $leasePath -PathType Leaf)) {
        throw "Publicacao $ExpectedScope interrompida sem lease de transacao; use o entrypoint estavel de rollback."
    }
    $leaseItem = Get-Item -LiteralPath $leasePath -Force
    if ($leaseItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Lease de publicacao invalido: reparse point recusado.'
    }
    try {
        $lease = Get-Content -LiteralPath $leasePath -Raw | ConvertFrom-Json
        $leasePid = [int]$lease.pid
        $leaseStart = [DateTimeOffset]::Parse(
            [string]$lease.process_started_at_utc,
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        ).ToUniversalTime()
        $leaseCreated = [DateTimeOffset]::Parse(
            [string]$lease.created_at_utc,
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal
        ).ToUniversalTime()
    }
    catch {
        throw 'Lease de publicacao invalido ou incompleto.'
    }
    if ([int]$lease.schema_version -ne 1 -or $leasePid -lt 1 -or
        [string]$lease.scope -ne $ExpectedScope -or
        [string]::IsNullOrWhiteSpace([string]$lease.transaction_id)) {
        throw "Lease de publicacao nao pertence ao escopo $ExpectedScope."
    }
    $now = [DateTimeOffset]::UtcNow
    $leaseAge = ($now - $leaseCreated).TotalMinutes
    $fileAge = ($now - [DateTimeOffset]$leaseItem.LastWriteTimeUtc).TotalMinutes
    if ($leaseAge -lt -1 -or $fileAge -lt -1 -or $leaseAge -gt 30 -or $fileAge -gt 30) {
        throw 'Lease de publicacao expirado; o runtime permanece bloqueado para rollback seguro.'
    }
    try { $leaseProcess = Get-Process -Id $leasePid -ErrorAction Stop }
    catch { throw 'Processo dono do lease de publicacao nao esta ativo.' }
    try {
        $actualStart = $leaseProcess.StartTime.ToUniversalTime()
    }
    catch { throw 'Nao foi possivel validar o processo dono do lease de publicacao.' }
    if ([Math]::Abs(($actualStart - $leaseStart.UtcDateTime).TotalSeconds) -gt 1) {
        throw 'PID do lease foi reutilizado; o runtime permanece bloqueado.'
    }
}

# O publicador conserva este junction enquanto a troca ainda nao foi confirmada.
# Em reboot/crash, iniciar o candidate antes de concluir ou reverter a transacao
# apagaria a fronteira de seguranca do rollback.
$interruptedReleaseLink = "$clipiaRoot.codex-previous"
$clipiaRuntimeTasks = @(
    'Clipia-API', 'Clipia-Control', 'Clipia-Dispatch', 'Clipia-Beat', 'Clipia-RenderNotebook',
    'Clipia-Frontend', 'Ops-Companion'
)
if ($TaskName -in $clipiaRuntimeTasks -and (Test-Path -LiteralPath $interruptedReleaseLink)) {
    Assert-LiveReleaseTransactionLease -ServicesRoot $servicesRoot -ExpectedScope Clipia
}
$secondaryReleaseGuards = [ordered]@{
    'StatusPage' = [pscustomobject]@{ Root = $statusRoot; Scope = 'StatusPage' }
    'Traco-Stack' = [pscustomobject]@{ Root = $tracoRoot; Scope = 'Traco' }
}
if ($secondaryReleaseGuards.Contains($TaskName)) {
    $guard = $secondaryReleaseGuards[$TaskName]
    if (Test-Path -LiteralPath "$($guard.Root).codex-previous") {
        Assert-LiveReleaseTransactionLease -ServicesRoot $servicesRoot -ExpectedScope ([string]$guard.Scope)
    }
}

function Set-ClipiaReleaseProvenance {
    $revisionPath = Join-Path $clipiaRoot 'DEPLOY_REVISION'
    if (Test-Path -LiteralPath $revisionPath -PathType Leaf) {
        $revision = (Get-Content -LiteralPath $revisionPath -Raw).Trim()
        if ($revision -match '^[0-9a-f]{7,40}$') { $env:GIT_SHA = $revision }
    }
    $manifestPath = Join-Path $clipiaRoot 'RELEASE-MANIFEST.json'
    if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
        try {
            $createdAt = [string]((Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json).created_at)
            if (-not [string]::IsNullOrWhiteSpace($createdAt)) { $env:DEPLOYED_AT = $createdAt }
        }
        catch { throw 'Release manifest is invalid.' }
    }
}
Set-ClipiaReleaseProvenance

switch ($TaskName) {
    'Data' {
        & (Join-Path $PSScriptRoot 'run-data-services.ps1') -SecretsPath $resolvedSecrets -DistroName $distro
    }
    'Clipia-API' {
        Set-ClipiaEnvironment
        Set-TaskEnvironment
        foreach ($key in @('JWT_SECRET', 'CORS_ORIGINS', 'METRICS_TOKEN', 'FRONTEND_URL', 'BACKEND_URL', 'TRUSTED_HOSTS')) {
            $value = Get-CurrentEnvironmentValue -Name $key
            [void](Assert-NotPlaceholder -Value $value -Name $key)
        }
        & (Join-Path $clipiaRoot 'scripts\_run-backend.ps1') -Root $clipiaRoot
    }
    'Clipia-Control' {
        Set-ClipiaEnvironment
        Set-TaskEnvironment
        & (Join-Path $clipiaRoot 'scripts\_run-worker.ps1') -Queue control -ExecutionTarget notebook -Concurrency 1 -PriorityClass BelowNormal
    }
    'Clipia-Dispatch' {
        Set-ClipiaEnvironment
        Set-TaskEnvironment
        & (Join-Path $clipiaRoot 'scripts\_run-worker.ps1') -Queue dispatch -ExecutionTarget notebook -Concurrency 1 -PriorityClass BelowNormal
    }
    'Clipia-Beat' {
        Set-ClipiaEnvironment
        Set-TaskEnvironment
        & (Join-Path $clipiaRoot 'scripts\_run-beat.ps1') -Root $clipiaRoot
    }
    'Clipia-RenderNotebook' {
        Set-ClipiaEnvironment
        Set-TaskEnvironment
        & (Join-Path $clipiaRoot 'scripts\run-notebook-worker.ps1')
    }
    'Clipia-Frontend' {
        Set-ConfiguredEnvironment -Keys @('SERVICE_RUNTIME_DIR', 'NODE_ENV', 'PORT', 'HOSTNAME')
        Set-TaskEnvironment
        & (Join-Path $clipiaRoot 'scripts\_run-frontend.ps1') -Root $clipiaRoot
    }
    'Traco-Stack' {
        Set-ConfiguredEnvironment -Keys @(
            'TU_DATABASE_URL', 'TRACO_DATABASE_URL', 'TRACO_WEB_DATABASE_URL',
            'NEXT_PUBLIC_BASE_PATH', 'NEXT_PUBLIC_ENGINE_URL', 'NEXT_PUBLIC_MOCK', 'NODE_ENV'
        )
        Set-TaskEnvironment
        # Todo estado mutavel do Traco vive fora da release. Sem estes defaults,
        # Next/engine tentariam criar .tu-data dentro do codigo somente leitura.
        $tracoStateRoot = Join-Path $runtimeDataRoot 'traco'
        $tracoStateDefaults = [ordered]@{
            TU_WAITLIST_DIR = Join-Path $tracoStateRoot 'waitlist'
            TU_FEEDBACK_DIR = Join-Path $tracoStateRoot 'feedback'
            TU_EVENTS_DIR = Join-Path $tracoStateRoot 'events-web'
            TU_EVENTS_PATH = Join-Path $tracoStateRoot 'events-engine\events.jsonl'
        }
        foreach ($entry in $tracoStateDefaults.GetEnumerator()) {
            if ([string]::IsNullOrWhiteSpace((Get-CurrentEnvironmentValue -Name $entry.Key))) {
                Set-Item -Path "env:$($entry.Key)" -Value ([string]$entry.Value)
            }
        }
        foreach ($directory in @(
            $env:TU_WAITLIST_DIR,
            $env:TU_FEEDBACK_DIR,
            $env:TU_EVENTS_DIR,
            (Split-Path -Parent $env:TU_EVENTS_PATH)
        )) {
            New-Item -ItemType Directory -Path $directory -Force | Out-Null
        }
        $dockerEnv = [string](Get-RequiredConfigValue -Config $config -Name 'DockerEnvPath')
        $env:DATABASE_URL = [string](Get-RequiredConfigValue -Config $config.Environment -Name 'TRACO_WEB_DATABASE_URL')
        while ($true) {
            & (Join-Path $tracoRoot 'scripts\run-notebook-services.ps1') -Root $tracoRoot `
                -WslDistro $distro -DockerEnvPath $dockerEnv
            Start-Sleep -Seconds 60
        }
    }
    'StatusPage' {
        Set-TaskEnvironment
        $statusPassword = Get-CurrentEnvironmentValue -Name 'APP_PASSWORD'
        $statusJwt = Get-CurrentEnvironmentValue -Name 'JWT_SECRET'
        [void](Assert-NotPlaceholder -Value $statusPassword -Name 'StatusPage.APP_PASSWORD')
        [void](Assert-NotPlaceholder -Value $statusJwt -Name 'StatusPage.JWT_SECRET')
        if ($statusPassword.Length -lt 12) { throw 'StatusPage.APP_PASSWORD precisa ter no minimo 12 caracteres.' }
        if ($statusJwt.Length -lt 32) { throw 'StatusPage.JWT_SECRET precisa ter no minimo 32 caracteres.' }
        foreach ($key in @(
            'WEB_ORIGIN', 'CLIPIA_ORIGIN', 'TRACO_LANDING_ORIGIN',
            'TRACO_APP_ORIGIN', 'OPS_COMPANION_ORIGIN', 'KINDLE_ALLOWED_CIDRS'
        )) {
            [void](Assert-NotPlaceholder -Value (Get-CurrentEnvironmentValue -Name $key) -Name "StatusPage.$key")
        }
        $expectedStatusOrigin = "https://$([string]$config.CloudflareHosts.Status)"
        if ((Get-CurrentEnvironmentValue -Name 'WEB_ORIGIN').TrimEnd('/') -ne $expectedStatusOrigin) {
            throw 'StatusPage.WEB_ORIGIN precisa corresponder ao hostname publico configurado.'
        }
        $apiRoot = Join-Path $statusRoot 'apps\api'
        $exe = Join-Path $apiRoot 'status-page.exe'
        Set-Location $apiRoot
        while ($true) {
            & $exe
            Start-Sleep -Seconds 5
        }
    }
    'Ops-Companion' {
        Set-ConfiguredEnvironment -Keys @(
            'REDIS_URL', 'BACKUP_ROOT', 'RESTORE_RESULT_PATH', 'STORAGE_DIR',
            'DESKTOP_HEARTBEAT_KEY', 'DESKTOP_HEARTBEAT_TTL_SECONDS', 'DISK_RESERVE_BYTES'
        )
        Set-TaskEnvironment
        Set-Location $clipiaRoot
        & (Join-Path $clipiaRoot '.venv312\Scripts\python.exe') -m scripts.notebook.ops_companion
    }
    'Cloudflared' {
        $cloudflared = [string](Get-RequiredConfigValue -Config $config -Name 'CloudflaredExe')
        $cloudflareConfig = [string](Get-RequiredConfigValue -Config $config -Name 'CloudflareConfigPath')
        & $cloudflared tunnel --config $cloudflareConfig run
    }
    'Archive' {
        Set-ConfiguredEnvironment -Keys @(
            'DATABASE_URL', 'CLIPIA_RCLONE_CRYPT_REMOTE', 'RCLONE_CONFIG', 'RCLONE_EXE', 'STORAGE_DIR'
        )
        Set-TaskEnvironment
        $python = Join-Path $clipiaRoot '.venv312\Scripts\python.exe'
        & (Join-Path $clipiaRoot 'scripts\archive-completed-jobs.ps1') -PythonPath $python
    }
    'Backup' {
        Set-ConfiguredEnvironment -Keys @(
            'CLIPIA_DATABASE_URL', 'TRACO_DATABASE_URL', 'CLIPIA_RCLONE_CRYPT_REMOTE', 'RCLONE_CONFIG', 'RCLONE_EXE'
        )
        Set-TaskEnvironment
        $statusDatabase = [string](Get-RequiredConfigValue -Config $config -Name 'StatusDatabasePath')
        $sampleProject = [string](Get-RequiredConfigValue -Config $config -Name 'SampleProjectPath')
        $backupRoot = [string](Get-RequiredConfigValue -Config $config -Name 'BackupRoot')
        & (Join-Path $clipiaRoot 'scripts\backup-services.ps1') -TracoRoot $tracoRoot `
            -StatusDatabasePath $statusDatabase -SampleProjectPath $sampleProject -BackupRoot $backupRoot
    }
    'RestoreDrill' {
        Set-ConfiguredEnvironment -Keys @('RESTORE_POSTGRES_ADMIN_URL')
        Set-TaskEnvironment
        $backupRoot = [string](Get-RequiredConfigValue -Config $config -Name 'BackupRoot')
        $restoreResult = [string](Get-RequiredConfigValue -Config $config -Name 'RestoreResultPath')
        $latest = Get-ChildItem -LiteralPath $backupRoot -Directory |
            Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName '.offsite-verified.json') } |
            Sort-Object Name -Descending | Select-Object -First 1
        if (-not $latest) { throw 'Nenhum backup local verificado para o teste de restauracao.' }
        & (Join-Path $PSScriptRoot 'run-data-services.ps1') -SecretsPath $resolvedSecrets `
            -DistroName $distro -Mode StartRestore
        try {
            & (Join-Path $clipiaRoot 'scripts\test-backup-restore.ps1') -BackupPath $latest.FullName `
                -ResultPath $restoreResult
            if ($LASTEXITCODE -ne 0) { throw 'Teste de restauracao falhou.' }
        }
        finally {
            & (Join-Path $PSScriptRoot 'run-data-services.ps1') -SecretsPath $resolvedSecrets `
                -DistroName $distro -Mode StopRestore
        }
    }
}
