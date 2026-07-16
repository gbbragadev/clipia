[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$ShareName = 'ClipiaMedia',
    [string]$FirewallRuleName = 'Clipia Media SMB over Tailscale'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not (Test-Administrator)) { throw 'Execute este script em um PowerShell elevado.' }
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repositoryRoot)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets
$runtimeDataRoot = [string](Get-RequiredConfigValue -Config $config -Name 'RuntimeDataRoot')
$mediaRoot = [string](Get-RequiredConfigValue -Config $config -Name 'MediaRoot')
$shareAccount = [string](Get-RequiredConfigValue -Config $config -Name 'MediaShareAccount')
$sharePassword = Assert-NotPlaceholder -Value ([string](Get-RequiredConfigValue -Config $config -Name 'MediaSharePassword')) -Name 'MediaSharePassword'
$sharePrincipal = "$env:COMPUTERNAME\$shareAccount"
$logPath = Join-Path (Split-Path -Parent $runtimeDataRoot) 'logs\storage-share.jsonl'
Write-StructuredLog -Path $logPath -Event 'storage-share' -Outcome 'started' -Data @{
    share = $ShareName; what_if = [bool]$WhatIfPreference
}

function Assert-MediaPath {
    param([string]$Path, [string]$DataRoot)
    $storageRoot = [IO.Path]::GetFullPath($DataRoot).TrimEnd('\')
    $candidate = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    if ($candidate.Equals($storageRoot, [StringComparison]::OrdinalIgnoreCase) -or
        -not $candidate.StartsWith($storageRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'O compartilhamento deve ser um subdiretorio dedicado do runtime data root.'
    }
    foreach ($blocked in @('service-backups', 'restore-tests', 'secrets', 'database', 'redis')) {
        if ($candidate -match "(?i)[\\/]$([regex]::Escape($blocked))([\\/]|$)") {
            throw 'Diretorio proibido para compartilhamento SMB.'
        }
    }
    return $candidate
}

$mediaRoot = Assert-MediaPath -Path $mediaRoot -DataRoot $runtimeDataRoot
$securePassword = ConvertTo-SecureString $sharePassword -AsPlainText -Force
if (-not (Get-LocalUser -Name $shareAccount -ErrorAction SilentlyContinue) -and
    $PSCmdlet.ShouldProcess($shareAccount, 'Criar conta local exclusiva do compartilhamento')) {
    New-LocalUser -Name $shareAccount -Password $securePassword -PasswordNeverExpires `
        -UserMayNotChangePassword -AccountNeverExpires -Description 'Clipia media share only' | Out-Null
}
if ($PSCmdlet.ShouldProcess($mediaRoot, 'Criar diretorio de midia e conceder Modify a conta dedicada')) {
    New-Item -ItemType Directory -Path $mediaRoot -Force | Out-Null
    $acl = Get-Acl -LiteralPath $mediaRoot
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $sharePrincipal, 'Modify', 'ContainerInherit,ObjectInherit', 'None', 'Allow'
    )
    $acl.SetAccessRule($rule)
    Set-Acl -LiteralPath $mediaRoot -AclObject $acl
}

$existingShare = Get-SmbShare -Name $ShareName -ErrorAction SilentlyContinue
if ($existingShare -and -not ([IO.Path]::GetFullPath($existingShare.Path).Equals($mediaRoot, [StringComparison]::OrdinalIgnoreCase))) {
    throw 'O nome do compartilhamento ja aponta para outro diretorio.'
}
if (-not $existingShare -and $PSCmdlet.ShouldProcess($ShareName, 'Criar SMB somente para a conta dedicada')) {
    New-SmbShare -Name $ShareName -Path $mediaRoot -FullAccess $sharePrincipal `
        -EncryptData $true -FolderEnumerationMode AccessBased -CachingMode None | Out-Null
}
if (Get-SmbShare -Name $ShareName -ErrorAction SilentlyContinue) {
    foreach ($access in @(Get-SmbShareAccess -Name $ShareName -ErrorAction SilentlyContinue)) {
        if ($access.AccountName -ne $sharePrincipal -and
            $PSCmdlet.ShouldProcess("$ShareName/$($access.AccountName)", 'Remover acesso publico')) {
            Revoke-SmbShareAccess -Name $ShareName -AccountName $access.AccountName -Force -Confirm:$false
        }
    }
}

# This host is a media appliance over SMB, not a general file server. Preserve
# Windows administrative shares, but remove any user-created publication other
# than the dedicated encrypted media share.
$allowedShares = @($ShareName, 'ADMIN$', 'C$', 'IPC$')
$removedShares = 0
foreach ($share in @(Get-SmbShare -ErrorAction Stop)) {
    if ($share.Special -or $share.Name -in $allowedShares) { continue }
    if ($PSCmdlet.ShouldProcess($share.Name, 'Remover compartilhamento fora da fronteira de midia')) {
        Remove-SmbShare -Name $share.Name -Force -Confirm:$false
        $removedShares++
    }
}

# Desabilita regras 445 amplas existentes; a unica allow criada abaixo usa a CGNAT do Tailscale.
foreach ($portFilter in @(Get-NetFirewallPortFilter -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -eq '445' })) {
    foreach ($rule in @(Get-NetFirewallRule -AssociatedNetFirewallPortFilter $portFilter -ErrorAction SilentlyContinue)) {
        if ($rule.DisplayName -ne $FirewallRuleName -and $rule.Direction -eq 'Inbound' -and
            $rule.Action -eq 'Allow' -and $rule.Enabled -eq 'True' -and
            $PSCmdlet.ShouldProcess($rule.DisplayName, 'Desabilitar regra SMB mais ampla')) {
            Disable-NetFirewallRule -Name $rule.Name | Out-Null
        }
    }
}
$firewall = Get-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
if ($firewall -and $PSCmdlet.ShouldProcess($FirewallRuleName, 'Recriar escopo exato Tailscale')) {
    Remove-NetFirewallRule -DisplayName $FirewallRuleName
    $firewall = $null
}
if (-not $firewall -and $PSCmdlet.ShouldProcess($FirewallRuleName, 'Permitir TCP 445 somente via Tailscale')) {
    New-NetFirewallRule -DisplayName $FirewallRuleName -Direction Inbound -Action Allow `
        -Protocol TCP -LocalPort 445 -RemoteAddress '100.64.0.0/10' -Profile Any | Out-Null
}
Write-StructuredLog -Path $logPath -Event 'storage-share' -Outcome 'complete' -Data @{
    share = $ShareName; removed_shares = $removedShares; what_if = [bool]$WhatIfPreference
}
