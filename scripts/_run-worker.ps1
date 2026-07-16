param(
    [ValidateSet('control', 'render.desktop', 'render.notebook')]
    [string]$Queue = 'render.desktop',

    [ValidateSet('desktop', 'notebook')]
    [string]$ExecutionTarget = 'desktop',

    [ValidateRange(1, 64)]
    [int]$Concurrency = 1,

    [ValidateSet('Normal', 'BelowNormal')]
    [string]$PriorityClass = 'Normal',

    [string]$PythonPath = '',

    [string]$RuntimePath = ''
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'worker-launcher-core.ps1')

if ($Queue -eq 'render.desktop' -and $ExecutionTarget -ne 'desktop') {
    throw 'render.desktop requires ExecutionTarget=desktop'
}
if ($Queue -eq 'render.notebook' -and $ExecutionTarget -ne 'notebook') {
    throw 'render.notebook requires ExecutionTarget=notebook'
}

$keys = @(
    'OPEN_ROUTER_API_KEY',
    'GROQ_API_KEY',
    'ELEVENLABS_API_KEY',
    'PEXELS_API_KEY',
    'OPENAI_API_KEY',
    'RCLONE_EXE',
    'TURNSTILE_SECRET_KEY',
    'REDIS_URL',
    'RENDER_BACKEND_URL'
)
foreach ($key in $keys) {
    $currentValue = [Environment]::GetEnvironmentVariable($key, 'Process')
    $userValue = [Environment]::GetEnvironmentVariable($key, 'User')
    if (-not $currentValue -and $userValue) {
        Set-Item -Path "env:$key" -Value $userValue
    }
}

$env:WORKER_EXECUTION_TARGET = $ExecutionTarget
$root = Split-Path -Parent $PSScriptRoot
$storage = if ($RuntimePath) {
    [IO.Path]::GetFullPath($RuntimePath)
} elseif ($env:SERVICE_RUNTIME_DIR) {
    Join-Path $env:SERVICE_RUNTIME_DIR 'clipia'
} else {
    Join-Path $root 'storage'
}
$python = if ($PythonPath) { [IO.Path]::GetFullPath($PythonPath) } else { Join-Path $root '.venv312\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python do worker nao encontrado: $python"
}
$queueLogName = $Queue.Replace('.', '-')
$workerLog = Join-Path $storage "worker-$queueLogName.log"
$workerErrorLog = Join-Path $storage "worker-$queueLogName.err.log"
New-Item -ItemType Directory -Force -Path $storage | Out-Null
Set-Location $root

# Only the control worker owns Celery Beat. Render workers consume one queue and
# never schedule control-plane tasks.
if ($Queue -eq 'control') {
    $existingBeat = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'celery' -and $_.CommandLine -match '\bbeat\b' }
    if (-not $existingBeat) {
        Start-Process -WindowStyle Hidden -FilePath $python `
            -ArgumentList '-m', 'celery', '-A', 'app.worker.celery_app', 'beat', '-s', (Join-Path $storage 'celerybeat-schedule'), '-l', 'info' `
            -WorkingDirectory $root `
            -RedirectStandardOutput (Join-Path $storage 'beat.log') `
            -RedirectStandardError (Join-Path $storage 'beat.err.log')
    }
}

$workerArguments = @(
    '-m', 'celery',
    '-A', 'app.worker.celery_app',
    'worker',
    '-l', 'info',
    "--concurrency=$Concurrency",
    '--pool=solo',
    "--queues=$Queue"
)

while ($true) {
    $attemptId = "{0}-{1}" -f $PID, [Guid]::NewGuid().ToString('N')
    $attemptOutputLog = Join-Path $storage "worker-$queueLogName.$attemptId.out.tmp"
    $attemptErrorLog = Join-Path $storage "worker-$queueLogName.$attemptId.err.tmp"
    $workerProcess = Start-Process -FilePath $python `
        -ArgumentList $workerArguments `
        -WorkingDirectory $root `
        -NoNewWindow `
        -PassThru `
        -RedirectStandardOutput $attemptOutputLog `
        -RedirectStandardError $attemptErrorLog
    if (-not $workerProcess.HasExited) {
        $workerProcess.PriorityClass = [System.Enum]::Parse(
            [System.Diagnostics.ProcessPriorityClass],
            $PriorityClass
        )
    }
    $workerProcess.WaitForExit()
    Merge-WorkerAttemptLog -AttemptPath $attemptOutputLog -DestinationPath $workerLog
    Merge-WorkerAttemptLog -AttemptPath $attemptErrorLog -DestinationPath $workerErrorLog
    Add-Content -Path $workerLog -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') Worker $Queue encerrou. Reiniciando em 5s..."
    Start-Sleep -Seconds 5
}
