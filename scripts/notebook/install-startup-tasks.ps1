[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$TaskPrefix = 'AlwaysOn'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not (Test-Administrator)) { throw 'Execute este script em um PowerShell elevado.' }
$unvalidatedSecrets = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $SecretsPath).Path)
$config = Import-PowerShellDataFile -LiteralPath $unvalidatedSecrets
$runtimeDataRoot = [string](Get-RequiredConfigValue -Config $config -Name 'RuntimeDataRoot')
$runtimeRoot = Split-Path -Parent $runtimeDataRoot
$clipiaRoot = [IO.Path]::GetFullPath([string](Get-RequiredConfigValue -Config $config -Name 'ClipiaRoot'))
$tracoRoot = [IO.Path]::GetFullPath([string](Get-RequiredConfigValue -Config $config -Name 'TracoRoot'))
$statusRoot = [IO.Path]::GetFullPath([string](Get-RequiredConfigValue -Config $config -Name 'StatusPageRoot'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $unvalidatedSecrets `
    -RepositoryRoots @($clipiaRoot, $tracoRoot, $statusRoot)
$servicesRoot = Split-Path -Parent $clipiaRoot
foreach ($codeRoot in @($clipiaRoot, $tracoRoot, $statusRoot)) {
    [void](Assert-PathWithin -Path $codeRoot -Root $servicesRoot -Label 'service code root')
}
$logPath = Join-Path $runtimeRoot 'logs\startup-tasks.jsonl'
Write-StructuredLog -Path $logPath -Event 'startup-tasks' -Outcome 'started' -Data @{
    task_prefix = $TaskPrefix; what_if = [bool]$WhatIfPreference
}
$serviceAccount = [string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccount')
$servicePassword = Assert-NotPlaceholder -Value ([string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccountPassword')) -Name 'ServiceAccountPassword'
$principalName = "$env:COMPUTERNAME\$serviceAccount"

function Assert-PlainInstallerPath {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label,
        [switch]$Leaf
    )
    if (-not (Test-Path -LiteralPath $Path)) { throw "$Label ausente." }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "$Label nao pode ser junction ou link."
    }
    if ($Leaf -and $item.PSIsContainer) { throw "$Label precisa ser arquivo." }
    if (-not $Leaf -and -not $item.PSIsContainer) { throw "$Label precisa ser diretorio." }
    return $item
}

# Agendamentos nunca apontam para staging, repositorio ou junction mutavel. O
# bundle e enderecado pelo hash do conteudo e passa a ser somente leitura para
# a conta de servico antes de qualquer tarefa referencia-lo.
$serviceOpsRoot = Join-Path $runtimeDataRoot 'ops\service'
[void](Assert-PathWithin -Path $serviceOpsRoot -Root $runtimeDataRoot -Label 'service launcher root')
[void](Assert-PlainInstallerPath -Path $runtimeDataRoot -Label 'RuntimeDataRoot')
$serviceLauncherFiles = @('common.ps1', 'run-service-task.ps1', 'run-data-services.ps1')
$sourceHashes = [ordered]@{}
foreach ($name in $serviceLauncherFiles) {
    $sourcePath = Join-Path $PSScriptRoot $name
    [void](Assert-PlainInstallerPath -Path $sourcePath -Label "launcher source $name" -Leaf)
    $sourceHashes[$name] = (Get-FileHash -LiteralPath $sourcePath -Algorithm SHA256).Hash.ToLowerInvariant()
}
$bundleMaterial = @($sourceHashes.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join "`n"
$sha256 = [Security.Cryptography.SHA256]::Create()
try {
    $bundleHash = ([BitConverter]::ToString(
        $sha256.ComputeHash([Text.Encoding]::UTF8.GetBytes($bundleMaterial))
    )).Replace('-', '').ToLowerInvariant()
}
finally { $sha256.Dispose() }
$serviceVersionRoot = Join-Path $serviceOpsRoot "v1-$bundleHash"
if ($PSCmdlet.ShouldProcess($serviceVersionRoot, 'Instalar launcher de servicos imutavel e versionado')) {
    New-Item -ItemType Directory -Path $serviceOpsRoot -Force | Out-Null
    [void](Assert-PlainInstallerPath -Path $serviceOpsRoot -Label 'service launcher root')
    if (-not (Test-Path -LiteralPath $serviceVersionRoot)) {
        $installRoot = Join-Path $serviceOpsRoot ('.install-' + [Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $installRoot -ErrorAction Stop | Out-Null
        try {
            foreach ($name in $serviceLauncherFiles) {
                Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) `
                    -Destination (Join-Path $installRoot $name) -ErrorAction Stop
            }
            $serviceManifest = [ordered]@{
                schema_version = 1
                bundle_sha256 = $bundleHash
                installed_at = (Get-Date).ToUniversalTime().ToString('o')
                files = $sourceHashes
            }
            $serviceManifest | ConvertTo-Json -Depth 4 | Set-Content `
                -LiteralPath (Join-Path $installRoot 'manifest.json') -Encoding UTF8
            Rename-Item -LiteralPath $installRoot -NewName (Split-Path -Leaf $serviceVersionRoot)
        }
        finally {
            if (Test-Path -LiteralPath $installRoot) { Remove-Item -LiteralPath $installRoot -Recurse -Force }
        }
    }
    [void](Assert-PlainInstallerPath -Path $serviceVersionRoot -Label 'service launcher version')
    foreach ($entry in $sourceHashes.GetEnumerator()) {
        $installedPath = Join-Path $serviceVersionRoot ([string]$entry.Key)
        [void](Assert-PlainInstallerPath -Path $installedPath -Label "installed launcher $($entry.Key)" -Leaf)
        $actualHash = (Get-FileHash -LiteralPath $installedPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actualHash -ne [string]$entry.Value) { throw "Hash invalido no launcher $($entry.Key)." }
    }
    $installedManifest = Join-Path $serviceVersionRoot 'manifest.json'
    [void](Assert-PlainInstallerPath -Path $installedManifest -Label 'service launcher manifest' -Leaf)
    $manifestPayload = Get-Content -LiteralPath $installedManifest -Raw | ConvertFrom-Json
    if ([string]$manifestPayload.bundle_sha256 -ne $bundleHash) {
        throw 'Manifesto do launcher de servicos nao corresponde ao bundle instalado.'
    }
    Set-PrivateDirectoryTreeAcl -Path $serviceOpsRoot -ServicePrincipal $principalName -ServiceRights 'RX'
}
$launcher = Join-Path $serviceVersionRoot 'run-service-task.ps1'
if (-not $WhatIfPreference) {
    [void](Assert-PlainInstallerPath -Path $launcher -Label 'stable service launcher' -Leaf)
}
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
$serviceSettings = New-ScheduledTaskSettingsSet -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$maintenanceSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 6) `
    -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$recoverySettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $principalName -LogonType Password -RunLevel Limited
# Register-ScheduledTask persiste a credencial como TASK_LOGON_PASSWORD; nao ha login automatico.

# Codigo e releases nao sao areas compartilhadas entre as contas interativas do
# notebook. Administradores publicam; a conta de servico somente le e executa.
# Isso impede que outro usuario Windows altere o processo 24/7 por acidente.
if ($PSCmdlet.ShouldProcess($servicesRoot, 'Restringir codigo e releases ao sistema, administradores e servico')) {
    Set-PrivateDirectoryTreeAcl -Path $servicesRoot -ServicePrincipal $principalName -ServiceRights 'RX'
    $frontendCache = Join-Path $clipiaRoot 'frontend\.next\cache'
    if (Test-Path -LiteralPath $frontendCache -PathType Container) {
        Set-PrivateDirectoryTreeAcl -Path $frontendCache -ServicePrincipal $principalName -ServiceRights 'M'
    }
}

function Register-AlwaysOnTask {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$ServiceTask,
        [Parameter(Mandatory = $true)][Microsoft.Management.Infrastructure.CimInstance[]]$Triggers,
        [Microsoft.Management.Infrastructure.CimInstance]$TaskSettings = $serviceSettings
    )
    $arguments = @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
        ('"{0}"' -f $launcher), '-TaskName', $ServiceTask, '-SecretsPath', ('"{0}"' -f $resolvedSecrets)
    ) -join ' '
    $action = New-ScheduledTaskAction -Execute $powershell -Argument $arguments -WorkingDirectory $clipiaRoot
    $definition = New-ScheduledTask -Action $action -Trigger $Triggers -Settings $TaskSettings -Principal $principal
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
    'Clipia-Dispatch' = 'Clipia-Dispatch'
    'Clipia-RenderNotebook' = 'Clipia-RenderNotebook'
    'Clipia-Beat' = 'Clipia-Beat'
    'Clipia-Frontend' = 'Clipia-Frontend'
    'Traco-Stack' = 'Traco-Stack'
    'StatusPage' = 'StatusPage'
    'Ops-Companion' = 'Ops-Companion'
    'Cloudflared' = 'Cloudflared'
}
foreach ($entry in $startupTasks.GetEnumerator()) {
    Register-AlwaysOnTask -Name $entry.Key -ServiceTask $entry.Value -Triggers @($startup, $resume)
}

# Scripts fora do release sobrevivem a troca atomica do junction. O binario de
# operacao e imutavel para a conta de servico; estado e logs ficam em outra
# arvore, onde ela possui somente Modify. A tarefa de recovery roda sob a conta
# que possui a distro WSL; o watchdog roda como SYSTEM e apenas a aciona.
$opsBinRoot = Join-Path $runtimeRoot 'ops-bin'
$opsStateRoot = Join-Path $runtimeRoot 'ops-state'
$opsLogRoot = Join-Path $opsStateRoot 'logs'
$watchdogSource = Join-Path $PSScriptRoot 'health-watchdog.ps1'
$recoverySource = Join-Path $PSScriptRoot 'recover-data-services.ps1'
$watchdogInstalled = Join-Path $opsBinRoot 'health-watchdog.ps1'
$recoveryInstalled = Join-Path $opsBinRoot 'recover-data-services.ps1'
if ($PSCmdlet.ShouldProcess($opsBinRoot, 'Instalar scripts operacionais imutaveis e proteger ACLs')) {
    New-Item -ItemType Directory -Path $opsBinRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $opsLogRoot -Force | Out-Null
    Copy-Item -LiteralPath $watchdogSource -Destination $watchdogInstalled -Force
    Copy-Item -LiteralPath $recoverySource -Destination $recoveryInstalled -Force
    Set-PrivateDirectoryTreeAcl -Path $opsBinRoot -ServicePrincipal $principalName -ServiceRights 'RX'
    Set-PrivateDirectoryTreeAcl -Path $opsStateRoot -ServicePrincipal $principalName -ServiceRights 'M'
}

# Os entrypoints que trocam o junction nao podem residir dentro do proprio
# junction ativo. Uma copia com hashes fica em RuntimeDataRoot\ops\release;
# somente SYSTEM/Administradores escrevem e a conta de servico apenas executa.
$releaseOpsRoot = Join-Path $runtimeDataRoot 'ops\release'
[void](Assert-PathWithin -Path $releaseOpsRoot -Root $runtimeDataRoot -Label 'release ops path')
$releaseEntrypoints = @(
    'release-common.ps1',
    'prepare-release.ps1',
    'publish-release.ps1',
    'rollback-release.ps1',
    'secondary-release-common.ps1',
    'seal-secondary-release.ps1',
    'publish-secondary-release.ps1',
    'rollback-secondary-release.ps1'
)
if ($PSCmdlet.ShouldProcess($releaseOpsRoot, 'Instalar entrypoints de release fora do junction ativo')) {
    if ((Test-Path -LiteralPath $releaseOpsRoot) -and
        ((Get-Item -LiteralPath $releaseOpsRoot -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'O diretorio de entrypoints de release nao pode ser junction ou link.'
    }
    New-Item -ItemType Directory -Path $releaseOpsRoot -Force | Out-Null
    $releaseManifest = [ordered]@{
        installed_at = (Get-Date).ToUniversalTime().ToString('o')
        files = [ordered]@{}
    }
    foreach ($entrypoint in $releaseEntrypoints) {
        $sourcePath = Join-Path $PSScriptRoot $entrypoint
        $destinationPath = Join-Path $releaseOpsRoot $entrypoint
        Copy-Item -LiteralPath $sourcePath -Destination $destinationPath -Force
        $releaseManifest.files[$entrypoint] = (Get-FileHash -LiteralPath $destinationPath -Algorithm SHA256).Hash
    }
    $releaseManifest | ConvertTo-Json -Depth 4 | Set-Content `
        -LiteralPath (Join-Path $releaseOpsRoot 'manifest.json') -Encoding UTF8
    Set-PrivateDirectoryTreeAcl -Path $releaseOpsRoot -ServicePrincipal $principalName -ServiceRights 'RX'
}

$recoveryAction = New-ScheduledTaskAction -Execute $powershell -Argument (
    '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -TaskPrefix "{1}" -StateRoot "{2}" -LogPath "{3}" -DistroName "{4}"' -f `
        $recoveryInstalled, $TaskPrefix, $opsStateRoot, (Join-Path $opsLogRoot 'data-recovery.jsonl'), `
        ([string](Get-RequiredConfigValue -Config $config -Name 'DistroName'))
) -WorkingDirectory $clipiaRoot
$recoveryDefinition = New-ScheduledTask -Action $recoveryAction -Settings $recoverySettings -Principal $principal
if ($PSCmdlet.ShouldProcess("$TaskPrefix-RecoverData", 'Registrar recovery WSL sob a conta de servicos')) {
    Register-ScheduledTask -TaskName "$TaskPrefix-RecoverData" -InputObject $recoveryDefinition `
        -User $principalName -Password $servicePassword -Force | Out-Null
}

$healthTrigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) `
    -RepetitionInterval (New-TimeSpan -Minutes 2)
$healthAction = New-ScheduledTaskAction -Execute $powershell -Argument (
    '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -TaskPrefix "{1}" -ClipiaRoot "{2}" -StateRoot "{3}" -LogPath "{4}"' -f `
        $watchdogInstalled, $TaskPrefix, $clipiaRoot, $opsStateRoot, `
        (Join-Path $opsLogRoot 'health-watchdog.log')
) -WorkingDirectory $clipiaRoot
$healthSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$healthPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$healthDefinition = New-ScheduledTask -Action $healthAction -Trigger @($startup, $healthTrigger) `
    -Settings $healthSettings -Principal $healthPrincipal
if ($PSCmdlet.ShouldProcess("$TaskPrefix-Clipia-Health", 'Registrar watchdog de liveness e dados')) {
    Register-ScheduledTask -TaskName "$TaskPrefix-Clipia-Health" -InputObject $healthDefinition -Force | Out-Null
}

foreach ($legacyTask in @('ClipIA Production Watchdog', 'ClipIA Tunnel Watchdog')) {
    if (Get-ScheduledTask -TaskName $legacyTask -ErrorAction SilentlyContinue) {
        Disable-ScheduledTask -TaskName $legacyTask | Out-Null
    }
}

$archiveDaily = New-ScheduledTaskTrigger -Daily -At '01:30'
$backupDaily = New-ScheduledTaskTrigger -Daily -At '02:30'
$restoreMonthly = New-ScheduledTaskTrigger -Weekly -WeeksInterval 4 -DaysOfWeek Sunday -At '04:00'
Register-AlwaysOnTask -Name 'Archive' -ServiceTask 'Archive' -Triggers @($startup, $archiveDaily) `
    -TaskSettings $maintenanceSettings
Register-AlwaysOnTask -Name 'Backup' -ServiceTask 'Backup' -Triggers @($startup, $backupDaily) `
    -TaskSettings $maintenanceSettings
Register-AlwaysOnTask -Name 'RestoreDrill' -ServiceTask 'RestoreDrill' -Triggers @($restoreMonthly) `
    -TaskSettings $maintenanceSettings

$tailscaleAction = New-ScheduledTaskAction -Execute $powershell `
    -Argument '-NoProfile -NonInteractive -Command "Start-Service -Name Tailscale -ErrorAction Stop"' `
    -WorkingDirectory $clipiaRoot
$tailscalePrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$tailscaleTask = New-ScheduledTask -Action $tailscaleAction -Trigger @($startup, $resume) `
    -Settings $serviceSettings -Principal $tailscalePrincipal
if ($PSCmdlet.ShouldProcess("$TaskPrefix-Tailscale", 'Registrar recuperacao do servico Tailscale')) {
    Register-ScheduledTask -TaskName "$TaskPrefix-Tailscale" -InputObject $tailscaleTask -Force | Out-Null
}
Write-StructuredLog -Path $logPath -Event 'startup-tasks' -Outcome 'complete' -Data @{
    task_prefix = $TaskPrefix; what_if = [bool]$WhatIfPreference
}
