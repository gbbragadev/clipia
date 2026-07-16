[CmdletBinding(SupportsShouldProcess = $true)]
param([Parameter(Mandatory = $true)][string]$ConfigPath)

$ErrorActionPreference = 'Stop'
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..')).TrimEnd('\')
$resolvedConfig = [IO.Path]::GetFullPath($ConfigPath)
if ($resolvedConfig.StartsWith($repositoryRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'A configuracao privada deve ficar fora do repositorio.'
}
$config = Import-PowerShellDataFile -LiteralPath $resolvedConfig
foreach ($key in @('ProjectRoot', 'PythonPath', 'RuntimePath', 'SshHost', 'SshUser', 'SshKeyPath', 'MediaRoot', 'MediaUser', 'MediaSecret')) {
    if ([string]::IsNullOrWhiteSpace([string]$config[$key]) -or [string]$config[$key] -match 'CHANGE_ME') {
        throw "Configuracao privada ausente: $key"
    }
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
$resumeEventClass = Get-CimClass -Namespace 'root/Microsoft/Windows/TaskScheduler' `
    -ClassName 'MSFT_TaskEventTrigger' -ErrorAction Stop
$resumeTrigger = New-CimInstance -ClientOnly -CimClass $resumeEventClass -Property @{
        Enabled = $true
        Delay = 'PT10S'
        Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">*[System[Provider[@Name="Microsoft-Windows-Power-Troubleshooter"] and EventID=1]]</Select></Query></QueryList>'
    }
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
$powerShell = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"

$taskSpecs = @(
    @{
        Name = 'AlwaysOn-Desktop-Tunnel'
        Script = Join-Path $PSScriptRoot 'run-notebook-tunnel.ps1'
    },
    @{
        Name = 'AlwaysOn-Desktop-Render'
        Script = Join-Path $PSScriptRoot 'run-render-worker.ps1'
    }
)

if ($PSCmdlet.ShouldProcess([string]$config.SshHost, 'Salvar credencial da share dedicada')) {
    $server = ([Uri]("file:" + ([string]$config.MediaRoot).Replace('\', '/'))).Host
    & "$env:SystemRoot\System32\cmdkey.exe" "/add:$server" "/user:$([string]$config.MediaUser)" "/pass:$([string]$config.MediaSecret)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao salvar credencial da share de midia.' }
}

foreach ($legacy in @('ClipIA Production', 'ClipIA Production Watchdog')) {
    if (Get-ScheduledTask -TaskName $legacy -ErrorAction SilentlyContinue) {
        Disable-ScheduledTask -TaskName $legacy | Out-Null
    }
}
foreach ($spec in $taskSpecs) {
    $arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$($spec.Script)`" -ConfigPath `"$resolvedConfig`""
    $action = New-ScheduledTaskAction -Execute $powerShell -Argument $arguments
    $definition = New-ScheduledTask -Action $action -Trigger @($logonTrigger, $resumeTrigger) `
        -Principal $principal -Settings $settings
    if ($PSCmdlet.ShouldProcess($spec.Name, 'Registrar tarefa interativa do worker opcional')) {
        Register-ScheduledTask -TaskName $spec.Name -InputObject $definition -Force | Out-Null
    }
}
if (-not $WhatIfPreference) {
    Start-ScheduledTask -TaskName 'AlwaysOn-Desktop-Tunnel'
    Start-Sleep -Seconds 3
    Start-ScheduledTask -TaskName 'AlwaysOn-Desktop-Render'
}
