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
if ($config.Environment -is [hashtable]) {
    foreach ($entry in $config.Environment.GetEnumerator()) {
        Set-Item -Path "env:$($entry.Key)" -Value ([string]$entry.Value)
    }
}
if ($config.TaskEnvironment -is [hashtable] -and $config.TaskEnvironment[$TaskName] -is [hashtable]) {
    foreach ($entry in $config.TaskEnvironment[$TaskName].GetEnumerator()) {
        Set-Item -Path "env:$($entry.Key)" -Value ([string]$entry.Value)
    }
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
        foreach ($key in @('JWT_SECRET', 'CORS_ORIGINS', 'METRICS_TOKEN', 'FRONTEND_URL', 'BACKEND_URL', 'TRUSTED_HOSTS')) {
            $item = Get-Item -Path "env:$key" -ErrorAction SilentlyContinue
            $value = if ($item) { [string]$item.Value } else { '' }
            [void](Assert-NotPlaceholder -Value $value -Name $key)
        }
        & (Join-Path $clipiaRoot 'scripts\_run-backend.ps1') -Root $clipiaRoot
    }
    'Clipia-Control' {
        & (Join-Path $clipiaRoot 'scripts\_run-worker.ps1') -Queue control -ExecutionTarget notebook -Concurrency 1 -PriorityClass BelowNormal
    }
    'Clipia-RenderNotebook' {
        & (Join-Path $clipiaRoot 'scripts\run-notebook-worker.ps1')
    }
    'Clipia-Frontend' {
        & (Join-Path $clipiaRoot 'scripts\_run-frontend.ps1') -Root $clipiaRoot
    }
    'Traco-Stack' {
        $dockerEnv = [string](Get-RequiredConfigValue -Config $config -Name 'DockerEnvPath')
        $env:DATABASE_URL = [string](Get-RequiredConfigValue -Config $config.Environment -Name 'TRACO_WEB_DATABASE_URL')
        while ($true) {
            & (Join-Path $tracoRoot 'scripts\run-notebook-services.ps1') -Root $tracoRoot `
                -WslDistro $distro -DockerEnvPath $dockerEnv
            Start-Sleep -Seconds 60
        }
    }
    'StatusPage' {
        $apiRoot = Join-Path $statusRoot 'apps\api'
        $exe = Join-Path $apiRoot 'status-page.exe'
        Set-Location $apiRoot
        while ($true) {
            & $exe
            Start-Sleep -Seconds 5
        }
    }
    'Ops-Companion' {
        Set-Location $clipiaRoot
        & (Join-Path $clipiaRoot '.venv312\Scripts\python.exe') -m scripts.notebook.ops_companion
    }
    'Cloudflared' {
        $cloudflared = [string](Get-RequiredConfigValue -Config $config -Name 'CloudflaredExe')
        $cloudflareConfig = [string](Get-RequiredConfigValue -Config $config -Name 'CloudflareConfigPath')
        & $cloudflared tunnel --config $cloudflareConfig run
    }
    'Archive' {
        $python = Join-Path $clipiaRoot '.venv312\Scripts\python.exe'
        & (Join-Path $clipiaRoot 'scripts\archive-completed-jobs.ps1') -PythonPath $python
    }
    'Backup' {
        $statusDatabase = [string](Get-RequiredConfigValue -Config $config -Name 'StatusDatabasePath')
        $sampleProject = [string](Get-RequiredConfigValue -Config $config -Name 'SampleProjectPath')
        $backupRoot = [string](Get-RequiredConfigValue -Config $config -Name 'BackupRoot')
        & (Join-Path $clipiaRoot 'scripts\backup-services.ps1') -TracoRoot $tracoRoot `
            -StatusDatabasePath $statusDatabase -SampleProjectPath $sampleProject -BackupRoot $backupRoot
    }
    'RestoreDrill' {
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
