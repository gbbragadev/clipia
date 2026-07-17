[CmdletBinding()]
param(
    [string]$TaskPrefix = 'AlwaysOn',
    [string]$StateRoot = 'C:\ProgramData\ClipiaAlwaysOn\ops-state',
    [string]$LogPath = '',
    [string]$DistroName = 'ClipiaServices',
    [string]$DeepHealthUrl = 'http://127.0.0.1:8005/health/deep',
    [int]$StartupTimeoutSeconds = 120,
    [int]$MinAttemptIntervalMinutes = 30
)

$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null
if ([string]::IsNullOrWhiteSpace($LogPath)) {
    $LogPath = Join-Path $StateRoot 'logs\data-recovery.jsonl'
}

function Write-RecoveryEvent([string]$Outcome, [hashtable]$Data = @{}) {
    $directory = Split-Path -Parent $LogPath
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    [ordered]@{
        timestamp = (Get-Date).ToUniversalTime().ToString('o')
        event = 'wsl-data-recovery'
        outcome = $Outcome
        data = $Data
    } | ConvertTo-Json -Depth 5 -Compress | Add-Content -LiteralPath $LogPath -Encoding UTF8
}

function Get-StateTimestamp([string]$Path) {
    $value = [datetime]::MinValue
    if (Test-Path -LiteralPath $Path) {
        [void][datetime]::TryParse((Get-Content -LiteralPath $Path -Raw).Trim(), [ref]$value)
    }
    return $value
}

function Test-PortListening([int]$Port) {
    return [bool](Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function Get-PostgresContainerId {
    $query = "docker ps --filter label=com.docker.compose.service=postgres --format '{{.ID}}' | head -n 1"
    $output = & wsl.exe -d $DistroName -- sh -lc $query 2>$null
    if ($LASTEXITCODE -ne 0) { return '' }
    return ([string]($output | Select-Object -First 1)).Trim()
}

function Test-PostgresReady {
    $containerId = Get-PostgresContainerId
    if ([string]::IsNullOrWhiteSpace($containerId)) { return $false }
    & wsl.exe -d $DistroName -- docker exec $containerId pg_isready -q 2>$null
    return $LASTEXITCODE -eq 0
}

function Test-RedisPing {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $client.ReceiveTimeout = 2000
        $client.SendTimeout = 2000
        $client.Connect('127.0.0.1', 6382)
        $stream = $client.GetStream()
        $payload = [Text.Encoding]::ASCII.GetBytes("*1`r`n`$4`r`nPING`r`n")
        $stream.Write($payload, 0, $payload.Length)
        $buffer = New-Object byte[] 64
        $length = $stream.Read($buffer, 0, $buffer.Length)
        if ($length -le 0) { return $false }
        return ([Text.Encoding]::ASCII.GetString($buffer, 0, $length)).StartsWith('+PONG')
    }
    catch { return $false }
    finally { $client.Dispose() }
}

function Test-DeepHealth {
    try {
        $ProgressPreference = 'SilentlyContinue'
        $deep = Invoke-RestMethod -Uri $DeepHealthUrl -TimeoutSec 8 -Headers @{
            'User-Agent' = 'ClipIA-Recovery/1.0'
        } -ErrorAction Stop
        return $deep.status -eq 'healthy' -and `
            $deep.checks.database.status -eq 'up' -and `
            $deep.checks.redis.status -eq 'up'
    }
    catch { return $false }
}

$dataTask = "$TaskPrefix-Data"
$apiTask = "$TaskPrefix-Clipia-API"
$attemptPath = Join-Path $StateRoot 'last-data-recovery-attempt.txt'
$successPath = Join-Path $StateRoot 'last-data-recovery-success.txt'
$startedAt = Get-Date
$stage = 'cooldown-check'

try {
    $lastAttempt = Get-StateTimestamp $attemptPath
    if ((Get-Date) - $lastAttempt -lt (New-TimeSpan -Minutes $MinAttemptIntervalMinutes)) {
        Write-RecoveryEvent 'suppressed' @{
            reason = 'attempt-cooldown'
            cooldown_minutes = $MinAttemptIntervalMinutes
        }
        return
    }

    Write-RecoveryEvent 'started'
    $stage = 'stop-data-task'
    if (Get-ScheduledTask -TaskName $dataTask -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $dataTask -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }

    # Grave a tentativa antes de reiniciar a distro dedicada. Mesmo se o
    # processo falhar depois, uma nova execucao imediata nao pode criar um loop
    # destrutivo. Nunca use `wsl --shutdown` aqui: ele encerraria tambem as
    # distros interativas que outras pessoas estejam usando no notebook.
    $stage = 'wsl-terminate-distro'
    Set-Content -LiteralPath $attemptPath -Value ((Get-Date).ToString('o')) -NoNewline
    & wsl.exe --terminate $DistroName
    if ($LASTEXITCODE -ne 0) { throw "wsl --terminate falhou para a distro configurada com codigo $LASTEXITCODE" }
    Start-Sleep -Seconds 8

    $stage = 'start-data-task'
    Start-ScheduledTask -TaskName $dataTask -ErrorAction Stop

    $deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
    $apiStartRequested = $false
    $postgresPort = $false
    $redisPort = $false
    $postgresReady = $false
    $redisReady = $false
    $deepReady = $false
    do {
        Start-Sleep -Seconds 2
        $postgresPort = Test-PortListening 5435
        $redisPort = Test-PortListening 6382
        if ($postgresPort -and $redisPort) {
            $stage = 'protocol-readiness'
            $postgresReady = Test-PostgresReady
            $redisReady = Test-RedisPing
        }
        if ($postgresReady -and $redisReady) {
            if (-not $apiStartRequested -and -not (Test-PortListening 8005)) {
                $apiTaskState = Get-ScheduledTask -TaskName $apiTask -ErrorAction Stop
                if ($apiTaskState.State -eq 'Running') {
                    Stop-ScheduledTask -TaskName $apiTask -ErrorAction Stop
                    Start-Sleep -Seconds 1
                }
                Start-ScheduledTask -TaskName $apiTask -ErrorAction Stop
                $apiStartRequested = $true
            }
            $stage = 'deep-health'
            $deepReady = Test-DeepHealth
        }
    } while ((-not $postgresReady -or -not $redisReady -or -not $deepReady) -and (Get-Date) -lt $deadline)

    if (-not $postgresPort -or -not $redisPort) {
        throw 'PostgreSQL/Redis nao abriram as portas dentro do timeout.'
    }
    if (-not $postgresReady) { throw 'PostgreSQL nao passou no pg_isready.' }
    if (-not $redisReady) { throw 'Redis nao respondeu PONG.' }
    if (-not $deepReady) { throw 'API nao confirmou database/redis saudaveis no deep health.' }

    $stage = 'complete'
    Set-Content -LiteralPath $successPath -Value ((Get-Date).ToString('o')) -NoNewline
    Write-RecoveryEvent 'recovered' @{
        elapsed_seconds = [int]((Get-Date) - $startedAt).TotalSeconds
        postgres = 'pg_isready'
        redis = 'pong'
        deep_health = 'healthy'
    }
}
catch {
    Write-RecoveryEvent 'failed' @{
        stage = $stage
        reason = $_.Exception.GetType().Name
    }
    throw
}
