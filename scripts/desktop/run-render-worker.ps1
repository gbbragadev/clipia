[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$ConfigPath)

$ErrorActionPreference = 'Stop'
$config = Import-PowerShellDataFile -LiteralPath $ConfigPath
$environment = $config.Environment
foreach ($key in @('DATABASE_URL', 'REDIS_URL', 'RENDER_BACKEND_URL', 'STORAGE_DIR', 'JWT_SECRET')) {
    $value = [string]$environment[$key]
    if ([string]::IsNullOrWhiteSpace($value) -or $value -match 'CHANGE_ME') {
        throw "Ambiente do worker ausente: $key"
    }
    Set-Item -Path "env:$key" -Value $value
}
$env:DATABASE_URL = [string]$environment.DATABASE_URL
$env:REDIS_URL = [string]$environment.REDIS_URL
$env:RENDER_BACKEND_URL = [string]$environment.RENDER_BACKEND_URL
$env:STORAGE_DIR = [string]$environment.STORAGE_DIR
$env:JWT_SECRET = [string]$environment.JWT_SECRET
if ($environment.DEVICE) { $env:DEVICE = [string]$environment.DEVICE }
$env:WORKER_EXECUTION_TARGET = 'desktop'

$projectRoot = [IO.Path]::GetFullPath([string]$config.ProjectRoot)
$pythonPath = [IO.Path]::GetFullPath([string]$config.PythonPath)
$runtimePath = [IO.Path]::GetFullPath([string]$config.RuntimePath)
$mediaRoot = [string]$config.MediaRoot
foreach ($path in @($projectRoot, $pythonPath)) {
    if (-not (Test-Path -LiteralPath $path)) { throw "Caminho do worker ausente: $path" }
}
New-Item -ItemType Directory -Path $runtimePath -Force | Out-Null

$revision = ''
$revisionPath = Join-Path $projectRoot 'DEPLOY_REVISION'
if (Test-Path -LiteralPath $revisionPath -PathType Leaf) {
    $revision = (Get-Content -LiteralPath $revisionPath -Raw).Trim()
}
elseif (Get-Command git.exe -ErrorAction SilentlyContinue) {
    $revision = [string](& git.exe -C $projectRoot rev-parse HEAD 2>$null)
    $revision = $revision.Trim()
}
if ($revision -notmatch '^[0-9a-f]{7,40}$') {
    throw 'Nao foi possivel provar a revisao do worker desktop.'
}
$env:GIT_SHA = $revision

function Test-TcpPort {
    param([int]$Port)
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $pending = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        return $pending.AsyncWaitHandle.WaitOne(1500) -and $client.Connected
    }
    catch { return $false }
    finally { $client.Dispose() }
}

function Test-MediaShare {
    $stdout = Join-Path $runtimePath 'share-check.out.tmp'
    $stderr = Join-Path $runtimePath 'share-check.err.tmp'
    Remove-Item -LiteralPath $stdout, $stderr -Force -ErrorAction SilentlyContinue
    $process = Start-Process -FilePath 'cmd.exe' -ArgumentList @('/d', '/c', 'dir', '/b', "`"$mediaRoot`"") `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    if (-not $process.WaitForExit(8000)) {
        $process.Kill()
        return $false
    }
    $exitCode = $process.ExitCode
    if ($null -ne $exitCode) { return $exitCode -eq 0 }

    # Some Windows PowerShell builds leave ExitCode null when Start-Process
    # redirects both streams, even after WaitForExit reports completion.
    $stdoutItem = Get-Item -LiteralPath $stdout -ErrorAction SilentlyContinue
    $stderrItem = Get-Item -LiteralPath $stderr -ErrorAction SilentlyContinue
    return $null -ne $stdoutItem -and $null -ne $stderrItem -and $stderrItem.Length -eq 0
}

while (-not ((Test-TcpPort -Port 15435) -and (Test-TcpPort -Port 16382) -and
        (Test-TcpPort -Port 18005) -and (Test-MediaShare))) {
    Start-Sleep -Seconds 5
}

& (Join-Path $projectRoot 'scripts\_run-worker.ps1') -Queue 'render.desktop' `
    -ExecutionTarget 'desktop' -Concurrency 1 -PriorityClass 'Normal' `
    -PythonPath $pythonPath -RuntimePath $runtimePath
