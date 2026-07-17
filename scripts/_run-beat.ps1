param(
    [string]$Root = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($Root)
$runtimeRoot = if ($env:SERVICE_RUNTIME_DIR) {
    Join-Path $env:SERVICE_RUNTIME_DIR 'clipia'
} else {
    Join-Path $root 'storage'
}
$python = Join-Path $root '.venv312\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Python do Beat nao encontrado.' }
New-Item -ItemType Directory -Path $runtimeRoot -Force | Out-Null
Set-Location $root

$arguments = @(
    '-m', 'celery', '-A', 'app.worker.celery_app', 'beat',
    '-s', (Join-Path $runtimeRoot 'celerybeat-schedule'), '-l', 'info'
)
$logPath = Join-Path $runtimeRoot 'beat.log'
while ($true) {
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $python @arguments *>&1 | Out-File -Append -Encoding utf8 $logPath
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) Beat encerrou; reiniciando em 5s."
    Start-Sleep -Seconds 5
}
