param(
    [string]$Root = (Split-Path -Parent $PSScriptRoot)
)

$keys = @('OPEN_ROUTER_API_KEY','GROQ_API_KEY','ELEVENLABS_API_KEY','PEXELS_API_KEY','OPENAI_API_KEY','TURNSTILE_SECRET_KEY','METRICS_TOKEN','TRUSTED_HOSTS')
foreach ($k in $keys) {
    $v = [Environment]::GetEnvironmentVariable($k, 'User')
    if ($v) { Set-Item -Path "env:$k" -Value $v }
}
$root = [IO.Path]::GetFullPath($Root)
$runtimeRoot = if ($env:SERVICE_RUNTIME_DIR) {
    Join-Path $env:SERVICE_RUNTIME_DIR 'clipia'
} else {
    Join-Path $root 'storage'
}
$logPath = Join-Path $runtimeRoot 'backend.log'
New-Item -ItemType Directory -Path $runtimeRoot -Force | Out-Null
$env:ENVIRONMENT = 'production'
Set-Location $root

function Get-BoundedIntegerSetting {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][int]$Default,
        [Parameter(Mandatory = $true)][int]$Minimum,
        [Parameter(Mandatory = $true)][int]$Maximum
    )
    $raw = [Environment]::GetEnvironmentVariable($Name, 'Process')
    if ([string]::IsNullOrWhiteSpace($raw)) { return $Default }
    $parsed = 0
    if (-not [int]::TryParse($raw, [ref]$parsed) -or $parsed -lt $Minimum -or $parsed -gt $Maximum) {
        throw "$Name precisa ser um inteiro entre $Minimum e $Maximum."
    }
    return $parsed
}

# Um processo permanece deliberado: locks de credito e metricas ainda sao
# process-local. O event loop assíncrono suporta a concorrencia web, enquanto os
# limites abaixo protegem o notebook contra rajadas e filas TCP sem teto.
$limitConcurrency = Get-BoundedIntegerSetting -Name 'API_LIMIT_CONCURRENCY' -Default 160 -Minimum 100 -Maximum 512
$backlog = Get-BoundedIntegerSetting -Name 'API_BACKLOG' -Default 256 -Minimum 128 -Maximum 2048
$keepAlive = Get-BoundedIntegerSetting -Name 'API_KEEP_ALIVE_SECONDS' -Default 5 -Minimum 1 -Maximum 30
$uvicornArguments = @(
    '-m', 'uvicorn', 'app.main:app', '--no-access-log',
    '--host', '127.0.0.1', '--port', '8005',
    '--workers', '1',
    '--limit-concurrency', "$limitConcurrency",
    '--backlog', "$backlog",
    '--timeout-keep-alive', "$keepAlive"
)
while ($true) {
    # Uvicorn emits normal startup messages on stderr. Windows PowerShell 5.1
    # turns those lines into NativeCommandError records and the service runner
    # invokes this script with ErrorActionPreference=Stop, which would terminate
    # an otherwise healthy API during startup.
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & .\.venv312\Scripts\python.exe @uvicornArguments *>&1 | Out-File -Append -Encoding utf8 $logPath
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    Add-Content -Path $logPath -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') Backend encerrou. Reiniciando em 5s..."
    Start-Sleep 5
}
