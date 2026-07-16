[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$TaskPrefix = 'AlwaysOn'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not (Test-Administrator)) { throw 'Execute este script em um PowerShell elevado.' }
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repositoryRoot)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets
$runtimeRoot = Split-Path -Parent ([string](Get-RequiredConfigValue -Config $config -Name 'RuntimeDataRoot'))
$logPath = Join-Path $runtimeRoot 'logs\startup-tasks.jsonl'
Write-StructuredLog -Path $logPath -Event 'startup-tasks' -Outcome 'started' -Data @{
    task_prefix = $TaskPrefix; what_if = [bool]$WhatIfPreference
}
$serviceAccount = [string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccount')
$servicePassword = Assert-NotPlaceholder -Value ([string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccountPassword')) -Name 'ServiceAccountPassword'
$principalName = "$env:COMPUTERNAME\$serviceAccount"
$launcher = Join-Path $PSScriptRoot 'run-service-task.ps1'
$powershell = (Get-Command powershell.exe -ErrorAction Stop).Source
$startup = New-ScheduledTaskTrigger -AtStartup
$resumeEventClass = Get-CimClass -Namespace 'Root/Microsoft/Windows/TaskScheduler' `
    -ClassName 'MSFT_TaskEventTrigger' -ErrorAction Stop
$resumeSubscription = "<QueryList><Query Id='0' Path='System'><Select Path='System'>" +
    "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]" +
    '</Select></Query></QueryList>'
$resume = New-CimInstance -CimClass $resumeEventClass -ClientOnly -Property @{
    Enabled = $true
    Subscription = $resumeSubscription
    Delay = 'PT10S'
}
$settings = New-ScheduledTaskSettingsSet -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $principalName -LogonType Password -RunLevel Limited
# Register-ScheduledTask persiste a credencial como TASK_LOGON_PASSWORD; nao ha login automatico.

function Register-AlwaysOnTask {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$ServiceTask,
        [Parameter(Mandatory = $true)][Microsoft.Management.Infrastructure.CimInstance[]]$Triggers
    )
    $arguments = @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
        ('"{0}"' -f $launcher), '-TaskName', $ServiceTask, '-SecretsPath', ('"{0}"' -f $resolvedSecrets)
    ) -join ' '
    $action = New-ScheduledTaskAction -Execute $powershell -Argument $arguments -WorkingDirectory $repositoryRoot
    $definition = New-ScheduledTask -Action $action -Trigger $Triggers -Settings $settings -Principal $principal
    $fullName = "$TaskPrefix-$Name"
    if ($PSCmdlet.ShouldProcess($fullName, 'Registrar tarefa sem login interativo')) {
        Register-ScheduledTask -TaskName $fullName -InputObject $definition `
            -User $principalName -Password $servicePassword -Force | Out-Null
    }
}

$startupTasks = [ordered]@{
    'Data' = 'Data'
    'Clipia-API' = 'Clipia-API'
    'Clipia-Control' = 'Clipia-Control'
    'Clipia-RenderNotebook' = 'Clipia-RenderNotebook'
    'Clipia-Frontend' = 'Clipia-Frontend'
    'Traco-Stack' = 'Traco-Stack'
    'StatusPage' = 'StatusPage'
    'Ops-Companion' = 'Ops-Companion'
    'Cloudflared' = 'Cloudflared'
}
foreach ($entry in $startupTasks.GetEnumerator()) {
    Register-AlwaysOnTask -Name $entry.Key -ServiceTask $entry.Value -Triggers @($startup, $resume)
}

$archiveDaily = New-ScheduledTaskTrigger -Daily -At '01:30'
$backupDaily = New-ScheduledTaskTrigger -Daily -At '02:30'
$restoreMonthly = New-ScheduledTaskTrigger -Weekly -WeeksInterval 4 -DaysOfWeek Sunday -At '04:00'
Register-AlwaysOnTask -Name 'Archive' -ServiceTask 'Archive' -Triggers @($startup, $archiveDaily)
Register-AlwaysOnTask -Name 'Backup' -ServiceTask 'Backup' -Triggers @($startup, $backupDaily)
Register-AlwaysOnTask -Name 'RestoreDrill' -ServiceTask 'RestoreDrill' -Triggers @($restoreMonthly)

$tailscaleAction = New-ScheduledTaskAction -Execute $powershell `
    -Argument '-NoProfile -NonInteractive -Command "Start-Service -Name Tailscale -ErrorAction Stop"'
$tailscalePrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$tailscaleTask = New-ScheduledTask -Action $tailscaleAction -Trigger @($startup, $resume) `
    -Settings $settings -Principal $tailscalePrincipal
if ($PSCmdlet.ShouldProcess("$TaskPrefix-Tailscale", 'Registrar recuperacao do servico Tailscale')) {
    Register-ScheduledTask -TaskName "$TaskPrefix-Tailscale" -InputObject $tailscaleTask -Force | Out-Null
}
Write-StructuredLog -Path $logPath -Event 'startup-tasks' -Outcome 'complete' -Data @{
    task_prefix = $TaskPrefix; what_if = [bool]$WhatIfPreference
}
