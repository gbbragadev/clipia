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
while ($true) {
    # Uvicorn emits normal startup messages on stderr. Windows PowerShell 5.1
    # turns those lines into NativeCommandError records and the service runner
    # invokes this script with ErrorActionPreference=Stop, which would terminate
    # an otherwise healthy API during startup.
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & .\.venv312\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8005 --no-access-log *>&1 | Out-File -Append -Encoding utf8 $logPath
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    Add-Content -Path $logPath -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') Backend encerrou. Reiniciando em 5s..."
    Start-Sleep 5
}
