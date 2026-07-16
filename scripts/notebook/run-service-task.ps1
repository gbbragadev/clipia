param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Data', 'Clipia-API', 'Clipia-Control', 'Clipia-RenderNotebook', 'Clipia-Frontend', 'Traco-Stack', 'StatusPage', 'Ops-Companion', 'Cloudflared', 'Archive', 'Backup', 'RestoreDrill')]
    [string]$TaskName,
    [Parameter(Mandatory = $true)][string]$SecretsPath
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$repo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repo)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets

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
$distro = if ($config.DistroName) { [string]$config.DistroName } else { 'ClipiaServices' }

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
