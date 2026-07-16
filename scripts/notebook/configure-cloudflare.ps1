[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$RuntimeRoot = 'C:\ProgramData\ClipiaAlwaysOn\cloudflared'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not (Test-Administrator)) { throw 'Execute este script em um PowerShell elevado.' }
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repositoryRoot)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets
$serviceAccount = [string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccount')
$servicePrincipal = "$env:COMPUTERNAME\$serviceAccount"
$tunnelId = Assert-NotPlaceholder -Value ([string](Get-RequiredConfigValue -Config $config -Name 'CloudflareTunnelId')) -Name 'CloudflareTunnelId'
$privateCredential = [string](Get-RequiredConfigValue -Config $config -Name 'CloudflareCredentialsPath')
$configPath = [string](Get-RequiredConfigValue -Config $config -Name 'CloudflareConfigPath')
$hosts = $config.CloudflareHosts
if ($hosts -isnot [hashtable]) { throw 'CloudflareHosts precisa ser um hashtable.' }
foreach ($key in @('Clipia', 'ClipiaWww', 'ClipiaApi', 'Traco', 'TracoWww', 'Status')) {
    if ([string]::IsNullOrWhiteSpace([string]$hosts[$key]) -or [string]$hosts[$key] -notmatch '^[A-Za-z0-9.-]+$') {
        throw "Hostname Cloudflare invalido: $key"
    }
    [void](Assert-NotPlaceholder -Value ([string]$hosts[$key]) -Name "CloudflareHosts.$key")
}
if ($tunnelId -notmatch '^[A-Za-z0-9-]+$') { throw 'CloudflareTunnelId invalido.' }
$privateCredential = Assert-SecretsOutsideRepository -SecretsPath $privateCredential -RepositoryRoots @($repositoryRoot)
$credentialTarget = Join-Path $RuntimeRoot (Split-Path -Leaf $privateCredential)
$configPath = Assert-PathWithin -Path $configPath -Root $RuntimeRoot -Label 'CloudflareConfigPath'
$logPath = Join-Path (Split-Path -Parent $RuntimeRoot) 'logs\cloudflare.jsonl'
Write-StructuredLog -Path $logPath -Event 'cloudflare-config' -Outcome 'started' -Data @{
    tunnel = $tunnelId; what_if = [bool]$WhatIfPreference
}

if ($PSCmdlet.ShouldProcess($credentialTarget, 'Copiar credencial de tunnel para runtime privado')) {
    New-Item -ItemType Directory -Path $RuntimeRoot -Force | Out-Null
    Copy-Item -LiteralPath $privateCredential -Destination $credentialTarget -Force
    Set-PrivateFileAcl -Path $credentialTarget -ServicePrincipal $servicePrincipal
}

# A negacao Kindle precisa preceder o catch-all do status. O engine e os probes
# internos nao aparecem em nenhuma regra publica.
$yaml = @"
tunnel: $tunnelId
credentials-file: $($credentialTarget.Replace('\', '/'))
no-autoupdate: true
ingress:
  - hostname: $($hosts.Clipia)
    service: http://127.0.0.1:3003
  - hostname: $($hosts.ClipiaWww)
    service: http://127.0.0.1:3003
  - hostname: $($hosts.ClipiaApi)
    path: ^/health/deep$
    service: http_status:404
  - hostname: $($hosts.ClipiaApi)
    service: http://127.0.0.1:8005
  - hostname: $($hosts.Traco)
    path: ^/app/api/health/deep$
    service: http_status:404
  - hostname: $($hosts.Traco)
    path: ^/app(/.*)?$
    service: http://127.0.0.1:3010
  - hostname: $($hosts.Traco)
    service: http://127.0.0.1:3011
  - hostname: $($hosts.TracoWww)
    path: ^/app/api/health/deep$
    service: http_status:404
  - hostname: $($hosts.TracoWww)
    path: ^/app(/.*)?$
    service: http://127.0.0.1:3010
  - hostname: $($hosts.TracoWww)
    service: http://127.0.0.1:3011
  - hostname: $($hosts.Status)
    path: ^/kindle(/.*)?$
    service: http_status:404
  - hostname: $($hosts.Status)
    service: http://127.0.0.1:8000
  - service: http_status:404
"@
if ($PSCmdlet.ShouldProcess($configPath, 'Gravar ingress notebook com Kindle privado')) {
    New-Item -ItemType Directory -Path (Split-Path -Parent $configPath) -Force | Out-Null
    [IO.File]::WriteAllText($configPath, $yaml, [Text.UTF8Encoding]::new($false))
    Set-PrivateFileAcl -Path $configPath -ServicePrincipal $servicePrincipal
}
Write-StructuredLog -Path $logPath -Event 'cloudflare-config' -Outcome 'complete' -Data @{
    tunnel = $tunnelId; what_if = [bool]$WhatIfPreference
}
