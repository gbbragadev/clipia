# Always-on liveness/dependency watchdog. Runs every two minutes as SYSTEM.
# Liveness may recycle only the hung listener. Deep health never restarts the API;
# it may trigger the dedicated service-account WSL recovery after three failures.

[CmdletBinding()]
param(
    [string]$TaskPrefix = 'AlwaysOn',
    [string]$ClipiaRoot = 'C:\Services\clipia',
    [string]$StateRoot = 'C:\ProgramData\ClipiaAlwaysOn\ops-state',
    [string]$LogPath = '',
    [int]$DataRecoveryCooldownMinutes = 30
)

$ErrorActionPreference = 'Continue'
New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null
if ([string]::IsNullOrWhiteSpace($LogPath)) {
    $LogPath = Join-Path $StateRoot 'logs\health-watchdog.log'
}
$logFile = $LogPath
New-Item -ItemType Directory -Path (Split-Path -Parent $logFile) -Force | Out-Null

function Write-WatchdogLog([string]$Message) {
    if ((Test-Path -LiteralPath $logFile) -and (Get-Item -LiteralPath $logFile).Length -gt 5MB) {
        Move-Item -LiteralPath $logFile -Destination "$logFile.1" -Force -ErrorAction SilentlyContinue
    }
    Add-Content -LiteralPath $logFile -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message)
}

function Test-PortListening([int]$Port) {
    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Test-HttpAlive([string]$Url, [int]$TimeoutSeconds = 5) {
    try {
        $ProgressPreference = 'SilentlyContinue'
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSeconds -Headers @{
            'User-Agent' = 'ClipIA-Liveness/1.0'
        } -ErrorAction Stop
        return [int]$response.StatusCode -eq 200
    }
    catch {
        # A rota errada (incluindo 404) nao prova que o processo esperado esta vivo.
        return $false
    }
}

function Get-DeepHealth {
    try {
        $ProgressPreference = 'SilentlyContinue'
        return Invoke-RestMethod -Uri 'http://127.0.0.1:8005/health/deep' -TimeoutSec 8 -Headers @{
            'User-Agent' = 'ClipIA-Dependency/1.0'
        }
    }
    catch { return $null }
}

function Get-Counter([string]$Name) {
    $path = Join-Path $StateRoot "fail-$Name.txt"
    if (-not (Test-Path -LiteralPath $path)) { return 0 }
    try { return [int]((Get-Content -LiteralPath $path -Raw).Trim()) } catch { return 0 }
}

function Set-Counter([string]$Name, [int]$Value) {
    $path = Join-Path $StateRoot "fail-$Name.txt"
    if ($Value -le 0) {
        Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    }
    else {
        Set-Content -LiteralPath $path -Value $Value -NoNewline -ErrorAction SilentlyContinue
    }
}

function Get-ClipiaListenerSpec([int]$Port) {
    $root = [IO.Path]::GetFullPath($ClipiaRoot).TrimEnd('\')
    $pythonPattern = [Regex]::Escape((Join-Path $root '.venv312\Scripts\python.exe'))
    $frontendPattern = [Regex]::Escape((Join-Path $root 'frontend'))
    switch ($Port) {
        8005 {
            return [pscustomobject]@{
                Port = 8005; Label = 'backend'
                CommandPattern = '(?i)' + $pythonPattern + '(?:"|\s).*?-m\s+uvicorn\s+app\.main:app\b.*?--port(?:=|\s+)8005\b'
            }
        }
        3003 {
            return [pscustomobject]@{
                Port = 3003; Label = 'frontend'
                CommandPattern = '(?i)' + $frontendPattern + '[\\/].*?[\\/]standalone[\\/]server\.js(?:"|\s|$)'
            }
        }
        8090 {
            return [pscustomobject]@{
                Port = 8090; Label = 'ops companion'
                CommandPattern = '(?i)' + $pythonPattern + '(?:"|\s).*?-m\s+scripts\.notebook\.ops_companion(?:\s|$)'
            }
        }
        default { throw "Listener Clipia desconhecido: $Port" }
    }
}

function Test-ProcessTreeCommandPattern([int]$ProcessId, [string]$CommandPattern) {
    $currentId = $ProcessId
    $visited = [Collections.Generic.HashSet[int]]::new()
    foreach ($depth in 0..4) {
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

function Get-OwnedListenerProcessIds($Spec) {
    $processIds = [Collections.Generic.HashSet[int]]::new()
    foreach ($connection in @(Get-NetTCPConnection -LocalPort $Spec.Port -State Listen -ErrorAction SilentlyContinue)) {
        if (-not (Test-ProcessTreeCommandPattern -ProcessId ([int]$connection.OwningProcess) `
            -CommandPattern ([string]$Spec.CommandPattern))) {
            throw "Port $($Spec.Port) pertence a processo inesperado; watchdog nao vai confiar nem encerrar."
        }
        [void]$processIds.Add([int]$connection.OwningProcess)
    }
    return @($processIds)
}

function Stop-ListeningProcess($Spec) {
    try { $owners = @(Get-OwnedListenerProcessIds -Spec $Spec) }
    catch {
        Write-WatchdogLog $_.Exception.Message
        return $false
    }
    foreach ($owner in $owners) {
        Write-WatchdogLog "Reciclando $($Spec.Label) PID $owner; o launcher supervisionado vai respawnar."
        Stop-Process -Id $owner -Force -ErrorAction SilentlyContinue
    }
    return $owners.Count -gt 0
}

function Start-ServiceTaskForMissingListener([string]$TaskName, [string]$Label) {
    try {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        if ($task.State -eq 'Running') {
            Write-WatchdogLog "$Label continua sem listener; encerrando launcher preso antes de reiniciar a tarefa."
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
            Start-Sleep -Seconds 1
        }
        Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        Write-WatchdogLog "Tarefa $TaskName iniciada para recuperar listener ausente de $Label."
        return $true
    }
    catch {
        Write-WatchdogLog "Falha ao iniciar tarefa $TaskName para $Label ($($_.Exception.GetType().Name))."
        return $false
    }
}

function Get-StateTimestamp([string]$Path) {
    $value = [datetime]::MinValue
    if (Test-Path -LiteralPath $Path) {
        [void][datetime]::TryParse((Get-Content -LiteralPath $Path -Raw).Trim(), [ref]$value)
    }
    return $value
}

function Get-LatestDataRecoveryTimestamp {
    $latest = [datetime]::MinValue
    foreach ($name in @(
        'last-data-recovery-trigger.txt',
        'last-data-recovery-attempt.txt',
        'last-data-recovery-success.txt'
    )) {
        $candidate = Get-StateTimestamp (Join-Path $StateRoot $name)
        if ($candidate -gt $latest) { $latest = $candidate }
    }
    return $latest
}

$frontendSpec = Get-ClipiaListenerSpec 3003
$backendSpec = Get-ClipiaListenerSpec 8005
$opsSpec = Get-ClipiaListenerSpec 8090

if (Test-PortListening $frontendSpec.Port) {
    $frontendOwned = $false
    try {
        [void](Get-OwnedListenerProcessIds -Spec $frontendSpec)
        $frontendOwned = $true
    }
    catch { Write-WatchdogLog $_.Exception.Message }
    if (-not $frontendOwned) {
        Set-Counter 'frontend' 0
    }
    elseif (Test-HttpAlive 'http://127.0.0.1:3003/') {
        Set-Counter 'frontend' 0
    }
    else {
        $count = (Get-Counter 'frontend') + 1
        Set-Counter 'frontend' $count
        Write-WatchdogLog "Frontend sem resposta ($count/2)."
        if ($count -ge 2) { [void](Stop-ListeningProcess $frontendSpec); Set-Counter 'frontend' 0 }
    }
}
else {
    $count = (Get-Counter 'frontend') + 1
    Set-Counter 'frontend' $count
    Write-WatchdogLog "Frontend sem listener ($count/2)."
    if ($count -ge 2 -and (Start-ServiceTaskForMissingListener "$TaskPrefix-Clipia-Frontend" 'frontend')) {
        Set-Counter 'frontend' 0
    }
}

if (Test-PortListening $backendSpec.Port) {
    $backendOwned = $false
    try {
        [void](Get-OwnedListenerProcessIds -Spec $backendSpec)
        $backendOwned = $true
    }
    catch { Write-WatchdogLog $_.Exception.Message }
    if (-not $backendOwned) {
        Set-Counter 'backend' 0
    }
    elseif (Test-HttpAlive 'http://127.0.0.1:8005/health') {
        Set-Counter 'backend' 0
    }
    else {
        $count = (Get-Counter 'backend') + 1
        Set-Counter 'backend' $count
        Write-WatchdogLog "Backend sem resposta ($count/3)."
        if ($count -ge 3) { [void](Stop-ListeningProcess $backendSpec); Set-Counter 'backend' 0 }
    }
}

else {
    $count = (Get-Counter 'backend') + 1
    Set-Counter 'backend' $count
    Write-WatchdogLog "Backend sem listener ($count/3)."
    if ($count -ge 3 -and (Start-ServiceTaskForMissingListener "$TaskPrefix-Clipia-API" 'backend')) {
        Set-Counter 'backend' 0
    }
}

if (Test-PortListening $opsSpec.Port) {
    try { [void](Get-OwnedListenerProcessIds -Spec $opsSpec) }
    catch { Write-WatchdogLog $_.Exception.Message }
}

$deep = Get-DeepHealth
$dataDown = $null -ne $deep -and (
    $deep.checks.database.status -ne 'up' -or $deep.checks.redis.status -ne 'up'
)
if (-not $dataDown) {
    Set-Counter 'data' 0
}
else {
    $count = (Get-Counter 'data') + 1
    Set-Counter 'data' $count
    Write-WatchdogLog "Dependencias de dados indisponiveis ($count/3); API nao sera reiniciada."
    if ($count -ge 3) {
        $stampPath = Join-Path $StateRoot 'last-data-recovery-trigger.txt'
        $lastRecovery = Get-LatestDataRecoveryTimestamp
        if ((Get-Date) - $lastRecovery -ge (New-TimeSpan -Minutes $DataRecoveryCooldownMinutes)) {
            try {
                $recoveryTask = Get-ScheduledTask -TaskName "$TaskPrefix-RecoverData" -ErrorAction Stop
                if ($recoveryTask.State -eq 'Running') {
                    Write-WatchdogLog "$TaskPrefix-RecoverData ja esta em execucao."
                    Set-Counter 'data' 0
                }
                else {
                    Write-WatchdogLog "Acionando $TaskPrefix-RecoverData apos falhas consecutivas."
                    Start-ScheduledTask -TaskName "$TaskPrefix-RecoverData" -ErrorAction Stop
                    $acceptedTask = $null
                    foreach ($attempt in 1..10) {
                        Start-Sleep -Milliseconds 250
                        $acceptedTask = Get-ScheduledTask -TaskName "$TaskPrefix-RecoverData" -ErrorAction Stop
                        if ($acceptedTask.State -eq 'Running') { break }
                    }
                    if ($acceptedTask.State -ne 'Running') {
                        throw 'A tarefa de recovery nao permaneceu em execucao apos o disparo.'
                    }
                    # O cooldown so comeca depois que o Task Scheduler iniciou
                    # de fato a tentativa sob a conta de servico.
                    Set-Content -LiteralPath $stampPath -Value ((Get-Date).ToString('o')) -NoNewline -ErrorAction Stop
                    Set-Counter 'data' 0
                }
            }
            catch {
                # Nao grava cooldown: uma falha de permissao/registro precisa ser
                # tentada novamente e permanecer visivel no contador/log.
                Write-WatchdogLog "Falha ao acionar $TaskPrefix-RecoverData ($($_.Exception.GetType().Name)); cooldown nao marcado."
            }
        }
        else {
            Write-WatchdogLog "Recovery de dados em cooldown; nenhum novo wsl --shutdown sera solicitado."
            Set-Counter 'data' 0
        }
    }
}
