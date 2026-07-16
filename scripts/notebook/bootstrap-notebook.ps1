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
        [Parameter(Mandatory = $true)][string]$ScriptText
    )
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($ScriptText))
    $runId = [Guid]::NewGuid().ToString('N')
    $stdout = Join-Path $RuntimeRoot "service-run-$runId.out"
    $stderr = Join-Path $RuntimeRoot "service-run-$runId.err"
    New-Item -ItemType Directory -Path $RuntimeRoot -Force | Out-Null
    try {
        $process = Start-Process -FilePath 'powershell.exe' -Credential $Credential -LoadUserProfile `
            -WindowStyle Hidden -Wait -PassThru -ArgumentList @(
                '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $encoded
            ) -RedirectStandardOutput $stdout -RedirectStandardError $stderr
        if ($process.ExitCode -ne 0) {
            throw "Comando no contexto da conta de servico falhou (exit=$($process.ExitCode))."
        }
        if (Test-Path -LiteralPath $stdout) {
            return @(Get-Content -LiteralPath $stdout -ErrorAction SilentlyContinue)
        }
    } finally {
        Remove-Item -LiteralPath $stdout, $stderr -Force -ErrorAction SilentlyContinue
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
$accountWasExisting = $null -ne $existingAccount
try {
    # Start-Process -Credential uses an interactive logon token. Existing hardened
    # accounts therefore need the deny rights removed only for this bootstrap window.
    if ($accountWasExisting -and $PSCmdlet.ShouldProcess($servicePrincipal, 'Remover temporariamente bloqueio de login durante o bootstrap')) {
        Remove-DenyInteractiveLogonRights -AccountName $servicePrincipal
    }

foreach ($repository in @($clipiaRoot, $tracoRoot, $statusRoot)) {
    if (-not $WhatIfPreference -and -not (Test-Path -LiteralPath $repository -PathType Container)) {
        throw 'Repositorio operacional ausente; copie e construa os projetos antes do bootstrap.'
    }
    if ($PSCmdlet.ShouldProcess($repository, 'Conceder somente leitura e execucao a conta de servico')) {
        & icacls.exe $repository /grant:r "${servicePrincipal}:(OI)(CI)(RX)" /T /C | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Falha ao conceder leitura dos repositorios.' }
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
        & icacls.exe $path /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)(F)' `
            '*S-1-5-32-544:(OI)(CI)(F)' "${servicePrincipal}:(OI)(CI)(M)" /T /C | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Falha ao preparar diretorio gravavel de runtime.' }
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
    & icacls.exe $wslInstallRoot /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)(F)' `
        '*S-1-5-32-544:(OI)(CI)(F)' "${servicePrincipal}:(OI)(CI)(F)" /T /C | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao proteger o diretorio WSL.' }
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
            "& wsl.exe --import $distroLiteral $installLiteral $rootFsLiteral --version 2; exit `$LASTEXITCODE"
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
systemctl enable docker
'@
if ($PSCmdlet.ShouldProcess($DistroName, 'Habilitar systemd e instalar Docker Engine/Compose')) {
    $bootstrapEncoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($linuxBootstrap))
    $distroLiteral = ConvertTo-PowerShellLiteral $DistroName
    Invoke-AsServiceAccount -Credential $credential -ScriptText (
        "& wsl.exe -d $distroLiteral -u root --exec bash -lc 'echo $bootstrapEncoded | base64 -d | bash'; exit `$LASTEXITCODE"
    ) | Out-Null
    Invoke-AsServiceAccount -Credential $credential -ScriptText "& wsl.exe --terminate $distroLiteral" | Out-Null
    Start-Sleep -Seconds 2
    Invoke-AsServiceAccount -Credential $credential -ScriptText (
        "& wsl.exe -d $distroLiteral -u root --exec systemctl start docker; exit `$LASTEXITCODE"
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

} finally {
    # A conta nunca fica interativa depois de sucesso ou falha. Em -WhatIf,
    # ShouldProcess mantem as duas alteracoes apenas como simulacao.
    if ((Get-LocalUser -Name $serviceAccount -ErrorAction SilentlyContinue) -and
        $PSCmdlet.ShouldProcess($servicePrincipal, 'Negar login local e RDP para a conta de servico')) {
        Add-DenyInteractiveLogonRights -AccountName $servicePrincipal
    }
}

Write-StructuredLog -Path $logPath -Event 'bootstrap' -Outcome 'complete' -Data @{
    account = $serviceAccount
    distro = $DistroName
    what_if = [bool]$WhatIfPreference
}
