[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$DistroName = 'ClipiaServices',
    [string]$RuntimeRoot = 'C:\ProgramData\ClipiaAlwaysOn'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')

if (-not (Test-Administrator)) {
    throw 'Execute este script em um PowerShell elevado.'
}
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repositoryRoot)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets
$serviceAccount = [string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccount')
$servicePassword = Assert-NotPlaceholder -Value ([string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccountPassword')) -Name 'ServiceAccountPassword'
$ubuntuRootFs = [string](Get-RequiredConfigValue -Config $config -Name 'UbuntuRootFsPath')
$wslInstallRoot = [string](Get-RequiredConfigValue -Config $config -Name 'WslInstallRoot')
$clipiaRoot = [string](Get-RequiredConfigValue -Config $config -Name 'ClipiaRoot')
$tracoRoot = [string](Get-RequiredConfigValue -Config $config -Name 'TracoRoot')
$statusRoot = [string](Get-RequiredConfigValue -Config $config -Name 'StatusPageRoot')
$runtimeDataRoot = [string](Get-RequiredConfigValue -Config $config -Name 'RuntimeDataRoot')
$backupRoot = [string](Get-RequiredConfigValue -Config $config -Name 'BackupRoot')
$restoreResult = [string](Get-RequiredConfigValue -Config $config -Name 'RestoreResultPath')
$serviceRuntime = [string](Get-RequiredConfigValue -Config $config.Environment -Name 'SERVICE_RUNTIME_DIR')
$dockerEnvPath = [string](Get-RequiredConfigValue -Config $config -Name 'DockerEnvPath')
$rcloneConfigPath = [string](Get-RequiredConfigValue -Config $config -Name 'RcloneConfigPath')
$cloudflareCredential = [string](Get-RequiredConfigValue -Config $config -Name 'CloudflareCredentialsPath')
$logPath = Join-Path $RuntimeRoot 'logs\bootstrap.jsonl'

function Invoke-AsServiceAccount {
    param(
        [Parameter(Mandatory = $true)][pscredential]$Credential,
        [Parameter(Mandatory = $true)][string]$ScriptText,
        [int]$TimeoutSeconds = 1800
    )
    $runId = [Guid]::NewGuid().ToString('N')
    $taskName = "AlwaysOn-Bootstrap-$runId"
    $runsRoot = Join-Path $serviceRuntime 'bootstrap-runs'
    [void](Assert-PathWithin -Path $runsRoot -Root $RuntimeRoot -Label 'bootstrap runs root')
    New-Item -ItemType Directory -Path $runsRoot -Force | Out-Null
    & icacls.exe $runsRoot /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)(F)' `
        '*S-1-5-32-544:(OI)(CI)(F)' "$($Credential.UserName):(OI)(CI)(M)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao proteger o diretorio de IPC do bootstrap.' }

    foreach ($orphan in @(Get-ScheduledTask -TaskName 'AlwaysOn-Bootstrap-*' -ErrorAction SilentlyContinue)) {
        if ($orphan.State -eq 'Running') { Stop-ScheduledTask -TaskName $orphan.TaskName -ErrorAction Stop }
        Unregister-ScheduledTask -TaskName $orphan.TaskName -Confirm:$false -ErrorAction Stop
        if (Get-ScheduledTask -TaskName $orphan.TaskName -ErrorAction SilentlyContinue) {
            throw "Nao foi possivel remover a tarefa orfa $($orphan.TaskName)."
        }
    }
    foreach ($orphanRun in @(Get-ChildItem -LiteralPath $runsRoot -Directory -ErrorAction SilentlyContinue)) {
        if ($orphanRun.Name -notmatch '^[0-9a-f]{32}$') { continue }
        [void](Assert-PathWithin -Path $orphanRun.FullName -Root $runsRoot -Label 'orphan bootstrap run')
        Remove-Item -LiteralPath $orphanRun.FullName -Recurse -Force -ErrorAction Stop
    }

    $runRoot = Join-Path $runsRoot $runId
    [void](Assert-PathWithin -Path $runRoot -Root $runsRoot -Label 'bootstrap run')
    New-Item -ItemType Directory -Path $runRoot | Out-Null
    & icacls.exe $runRoot /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)(F)' `
        '*S-1-5-32-544:(OI)(CI)(F)' "$($Credential.UserName):(OI)(CI)(M)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao proteger a execucao temporaria do bootstrap.' }

    $scriptPath = Join-Path $runRoot 'run.ps1'
    $stdout = Join-Path $runRoot 'stdout.txt'
    $stderr = Join-Path $runRoot 'stderr.txt'
    $resultPath = Join-Path $runRoot 'result.json'
    $payload = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($ScriptText))
    $stdoutLiteral = ConvertTo-PowerShellLiteral $stdout
    $stderrLiteral = ConvertTo-PowerShellLiteral $stderr
    $resultLiteral = ConvertTo-PowerShellLiteral $resultPath
    $wrapper = @"
`$ErrorActionPreference = 'Stop'
`$stdout = $stdoutLiteral
`$stderr = $stderrLiteral
`$resultPath = $resultLiteral
`$resultTemporary = `$resultPath + '.tmp'
try {
    `$scriptText = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('$payload'))
    `$script = [scriptblock]::Create(`$scriptText)
    `$global:LASTEXITCODE = 0
    `$output = @(& `$script 2>&1 | ForEach-Object { [string]`$_ })
    [IO.File]::WriteAllLines(`$stdout, [string[]]`$output, [Text.UTF8Encoding]::new(`$false))
    `$exitCode = if (`$null -eq `$LASTEXITCODE) { 0 } else { [int]`$LASTEXITCODE }
    `$result = [ordered]@{ exit_code = `$exitCode }
}
catch {
    `$exitCode = 1
    [IO.File]::WriteAllText(`$stderr, `$_.Exception.ToString(), [Text.UTF8Encoding]::new(`$false))
    `$result = [ordered]@{ exit_code = 1 }
}
[IO.File]::WriteAllText(`$resultTemporary, (`$result | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new(`$false))
[IO.File]::Move(`$resultTemporary, `$resultPath)
exit `$exitCode
"@
    [IO.File]::WriteAllText($scriptPath, $wrapper, [Text.UTF8Encoding]::new($false))
    try {
        $arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}"' -f $scriptPath
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
        $principal = New-ScheduledTaskPrincipal -UserId $Credential.UserName -LogonType Password -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds $TimeoutSeconds)
        $definition = New-ScheduledTask -Action $action -Principal $principal -Settings $settings
        $taskPassword = $Credential.GetNetworkCredential().Password
        Register-ScheduledTask -TaskName $taskName -InputObject $definition -User $Credential.UserName `
            -Password $taskPassword -Force | Out-Null
        $startedAt = Get-Date
        Start-ScheduledTask -TaskName $taskName -ErrorAction Stop
        $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
        $launchDeadline = (Get-Date).AddSeconds(15)
        while (-not (Test-Path -LiteralPath $resultPath) -and (Get-Date) -lt $deadline) {
            $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
            if (-not $task) { throw 'A tarefa temporaria desapareceu antes de publicar o resultado.' }
            if ((Get-Date) -ge $launchDeadline -and $task.State -ne 'Running') {
                $info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction Stop
                if ($info.LastRunTime -lt $startedAt.AddSeconds(-1)) {
                    throw "A tarefa temporaria nao iniciou (result=$($info.LastTaskResult))."
                }
                throw "A tarefa temporaria terminou sem resultado (result=$($info.LastTaskResult))."
            }
            Start-Sleep -Seconds 2
        }
        if (-not (Test-Path -LiteralPath $resultPath)) {
            $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
            throw "Comando da conta de servico excedeu ${TimeoutSeconds}s (state=$($task.State))."
        }
        $result = Get-Content -LiteralPath $resultPath -Raw | ConvertFrom-Json
        if ([int]$result.exit_code -ne 0) {
            $detail = if (Test-Path -LiteralPath $stderr) { Get-Content -LiteralPath $stderr -Raw } else { '' }
            throw "Comando no contexto da conta de servico falhou (exit=$($result.exit_code)). $detail"
        }
        if (Test-Path -LiteralPath $stdout) {
            return @(
                Get-Content -LiteralPath $stdout -ErrorAction Stop |
                    ForEach-Object { ([string]$_) -replace ([char]0), '' }
            )
        }
    }
    finally {
        $cleanupErrors = @()
        try {
            $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
            if ($task -and $task.State -eq 'Running') {
                Stop-ScheduledTask -TaskName $taskName -ErrorAction Stop
                $stopDeadline = (Get-Date).AddSeconds(10)
                do {
                    Start-Sleep -Milliseconds 250
                    $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
                } while ($task -and $task.State -eq 'Running' -and (Get-Date) -lt $stopDeadline)
                if ($task -and $task.State -eq 'Running') { throw 'A tarefa temporaria nao parou durante o cleanup.' }
            }
            if ($task) { Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction Stop }
            if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
                throw 'A tarefa temporaria permaneceu registrada depois do cleanup.'
            }
        }
        catch { $cleanupErrors += $_.Exception.Message }
        try {
            if (Test-Path -LiteralPath $runRoot) {
                [void](Assert-PathWithin -Path $runRoot -Root $runsRoot -Label 'bootstrap cleanup')
                Remove-Item -LiteralPath $runRoot -Recurse -Force -ErrorAction Stop
            }
            if (Test-Path -LiteralPath $runRoot) { throw 'O diretorio temporario permaneceu depois do cleanup.' }
        }
        catch { $cleanupErrors += $_.Exception.Message }
        if ($cleanupErrors.Count -gt 0) { throw "Cleanup do bootstrap falhou: $($cleanupErrors -join ' | ')" }
    }
}

$securePassword = ConvertTo-SecureString $servicePassword -AsPlainText -Force
$credential = [pscredential]::new("$env:COMPUTERNAME\$serviceAccount", $securePassword)
$existingAccount = Get-LocalUser -Name $serviceAccount -ErrorAction SilentlyContinue
if (-not $existingAccount -and $PSCmdlet.ShouldProcess($serviceAccount, 'Criar conta local exclusiva de servicos')) {
    New-LocalUser -Name $serviceAccount -Password $securePassword -PasswordNeverExpires `
        -UserMayNotChangePassword -AccountNeverExpires -Description 'Clipia always-on services' | Out-Null
    Write-StructuredLog -Path $logPath -Event 'service-account' -Outcome 'created' -Data @{ account = $serviceAccount }
}
$servicePrincipal = "$env:COMPUTERNAME\$serviceAccount"
if ($PSCmdlet.ShouldProcess($servicePrincipal, 'Conceder logon em lote para tarefas sem usuario conectado')) {
    Add-BatchLogonRight -AccountName $servicePrincipal
}
if ($PSCmdlet.ShouldProcess($servicePrincipal, 'Negar login local e RDP para a conta de servico')) {
    Add-DenyInteractiveLogonRights -AccountName $servicePrincipal
}

foreach ($repository in @($clipiaRoot, $tracoRoot, $statusRoot)) {
    if (-not $WhatIfPreference -and -not (Test-Path -LiteralPath $repository -PathType Container)) {
        throw 'Repositorio operacional ausente; copie e construa os projetos antes do bootstrap.'
    }
    if ($PSCmdlet.ShouldProcess($repository, 'Conceder somente leitura e execucao a conta de servico')) {
        Grant-DirectoryTreeAccess -Path $repository -ServicePrincipal $servicePrincipal -ServiceRights 'RX'
    }
}

$writablePaths = @(
    $runtimeDataRoot,
    $backupRoot,
    (Split-Path -Parent $restoreResult),
    $serviceRuntime,
    (Join-Path $RuntimeRoot 'logs'),
    (Join-Path $clipiaRoot 'frontend\.next\cache')
) | Select-Object -Unique
foreach ($path in $writablePaths) {
    if ($path -notlike "$clipiaRoot*") {
        [void](Assert-PathWithin -Path $path -Root $RuntimeRoot -Label 'runtime writable path')
    }
    if ($PSCmdlet.ShouldProcess($path, 'Criar runtime e conceder Modify a conta de servico')) {
        New-Item -ItemType Directory -Path $path -Force | Out-Null
        Set-PrivateDirectoryTreeAcl -Path $path -ServicePrincipal $servicePrincipal -ServiceRights 'M'
    }
}

foreach ($privateFile in @($resolvedSecrets, $dockerEnvPath, $cloudflareCredential, $rcloneConfigPath)) {
    if (-not $WhatIfPreference -and -not (Test-Path -LiteralPath $privateFile -PathType Leaf)) {
        throw 'Arquivo privado operacional ausente.'
    }
    if ($PSCmdlet.ShouldProcess($privateFile, 'Restringir arquivo ao sistema, administradores e servico')) {
        Set-PrivateFileAcl -Path $privateFile -ServicePrincipal $servicePrincipal
    }
}

$winlogon = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' -ErrorAction SilentlyContinue
if ($winlogon.AutoAdminLogon -eq '1' -and $winlogon.DefaultUserName -eq $serviceAccount) {
    throw 'A conta de servico nao pode usar login automatico.'
}

if ($PSCmdlet.ShouldProcess('Windows Subsystem for Linux', 'Garantir recursos sem instalar distribuicao interativa')) {
    & wsl.exe --status *> $null
    if ($LASTEXITCODE -ne 0) {
        & wsl.exe --install --no-distribution
        if ($LASTEXITCODE -ne 0) { throw 'Falha ao habilitar WSL; reinicie o Windows e execute novamente.' }
    }
}

if ($PSCmdlet.ShouldProcess($wslInstallRoot, 'Preparar diretorio da distribuicao WSL')) {
    New-Item -ItemType Directory -Path $wslInstallRoot -Force | Out-Null
    Set-PrivateDirectoryTreeAcl -Path $wslInstallRoot -ServicePrincipal $servicePrincipal -ServiceRights 'F'
}

$distroList = @()
if (-not $WhatIfPreference) {
    $distroList = @(Invoke-AsServiceAccount -Credential $credential -ScriptText '& wsl.exe --list --quiet')
}
if ($distroList -notcontains $DistroName) {
    if (-not $WhatIfPreference -and -not (Test-Path -LiteralPath $ubuntuRootFs -PathType Leaf)) {
        throw 'UbuntuRootFsPath nao existe; use um rootfs oficial ja baixado.'
    }
    if ($PSCmdlet.ShouldProcess($DistroName, 'Importar Ubuntu WSL2 sob a conta de servico')) {
        $distroLiteral = ConvertTo-PowerShellLiteral $DistroName
        $installLiteral = ConvertTo-PowerShellLiteral (Join-Path $wslInstallRoot $DistroName)
        $rootFsLiteral = ConvertTo-PowerShellLiteral ([IO.Path]::GetFullPath($ubuntuRootFs))
        Invoke-AsServiceAccount -Credential $credential -ScriptText (
            "& wsl.exe --import $distroLiteral $installLiteral $rootFsLiteral --version 2"
        ) | Out-Null
        Write-StructuredLog -Path $logPath -Event 'wsl-import' -Outcome 'created' -Data @{ distro = $DistroName }
    }
}

$wslConfig = "[wsl2]`nmemory=6GB`nprocessors=4`nswap=2GB`n"
if ($PSCmdlet.ShouldProcess("$serviceAccount\.wslconfig", 'Aplicar limites 6GB/4 CPUs')) {
    $content = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($wslConfig))
    Invoke-AsServiceAccount -Credential $credential -ScriptText @"
`$target = Join-Path `$env:USERPROFILE '.wslconfig'
[IO.File]::WriteAllBytes(`$target, [Convert]::FromBase64String('$content'))
"@ | Out-Null
}

$linuxBootstrap = @'
set -euo pipefail
printf '[boot]\nsystemd=true\n' >/etc/wsl.conf
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl gnupg
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu %s stable\n' "$(dpkg --print-architecture)" "$VERSION_CODENAME" >/etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
'@
$dockerActivation = @'
set -uo pipefail
for attempt in $(seq 1 30); do
  if systemctl enable --now docker 2>&1 &&
     systemctl is-enabled --quiet docker &&
     systemctl is-active --quiet docker; then
    exit 0
  fi
  sleep 2
done
systemctl status docker --no-pager 2>&1
exit 1
'@
if ($PSCmdlet.ShouldProcess($DistroName, 'Habilitar systemd e instalar Docker Engine/Compose')) {
    $bootstrapEncoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($linuxBootstrap))
    $activationEncoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($dockerActivation))
    $distroLiteral = ConvertTo-PowerShellLiteral $DistroName
    Invoke-AsServiceAccount -Credential $credential -ScriptText (
        "& wsl.exe -d $distroLiteral -u root --exec bash -lc 'echo $bootstrapEncoded | base64 -d | bash'"
    ) | Out-Null
    Invoke-AsServiceAccount -Credential $credential -ScriptText "& wsl.exe --terminate $distroLiteral" | Out-Null
    Start-Sleep -Seconds 2
    Invoke-AsServiceAccount -Credential $credential -ScriptText (
        "& wsl.exe -d $distroLiteral -u root --exec bash -lc 'echo $activationEncoded | base64 -d | bash'"
    ) | Out-Null
}

if ($PSCmdlet.ShouldProcess('Plano de energia AC', 'Desabilitar suspensao e acao da tampa somente na tomada')) {
    & powercfg.exe /change standby-timeout-ac 0
    & powercfg.exe /change monitor-timeout-ac 10
    & powercfg.exe /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
    & powercfg.exe /setactive SCHEME_CURRENT
}

$tailscale = Get-Service -Name 'Tailscale' -ErrorAction SilentlyContinue
if ($tailscale -and $PSCmdlet.ShouldProcess('Tailscale', 'Configurar inicio automatico e iniciar')) {
    Set-Service -Name 'Tailscale' -StartupType Automatic
    if ($tailscale.Status -ne 'Running') { Start-Service -Name 'Tailscale' }
}

Write-StructuredLog -Path $logPath -Event 'bootstrap' -Outcome 'complete' -Data @{
    account = $serviceAccount
    distro = $DistroName
    what_if = [bool]$WhatIfPreference
}
