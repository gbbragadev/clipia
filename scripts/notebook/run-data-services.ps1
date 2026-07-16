[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$DistroName = 'ClipiaServices'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repositoryRoot)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets
$clipiaRoot = [string](Get-RequiredConfigValue -Config $config -Name 'ClipiaRoot')
$tracoRoot = [string](Get-RequiredConfigValue -Config $config -Name 'TracoRoot')
$statusRoot = [string](Get-RequiredConfigValue -Config $config -Name 'StatusPageRoot')
$dockerEnvPath = [string](Get-RequiredConfigValue -Config $config -Name 'DockerEnvPath')
$dockerEnvPath = Assert-SecretsOutsideRepository -SecretsPath $dockerEnvPath `
    -RepositoryRoots @($clipiaRoot, $tracoRoot, $statusRoot)

foreach ($path in @($dockerEnvPath, (Join-Path $clipiaRoot 'docker-compose.yml'), (Join-Path $tracoRoot 'infra\docker-compose.yml'))) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Arquivo operacional ausente." }
}

function Convert-WslPath([string]$Path) {
    $value = (& wsl.exe -d $DistroName --exec wslpath -a ([IO.Path]::GetFullPath($Path)) | Select-Object -Last 1)
    if ($LASTEXITCODE -ne 0 -or -not $value) { throw 'Falha ao converter caminho para o WSL.' }
    return $value.Trim()
}

$linuxEnv = Convert-WslPath $dockerEnvPath
$clipiaCompose = Convert-WslPath (Join-Path $clipiaRoot 'docker-compose.yml')
$tracoCompose = Convert-WslPath (Join-Path $tracoRoot 'infra\docker-compose.yml')
if ($PSCmdlet.ShouldProcess('Clipia PostgreSQL/Redis', 'Iniciar containers no Docker Engine WSL')) {
    & wsl.exe -d $DistroName --exec docker compose --env-file $linuxEnv -f $clipiaCompose up -d postgres redis
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao iniciar os dados do Clipia.' }
}
if ($PSCmdlet.ShouldProcess('Traco PostgreSQL', 'Iniciar container no Docker Engine WSL')) {
    & wsl.exe -d $DistroName --exec docker compose --env-file $linuxEnv -f $tracoCompose up -d db
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao iniciar os dados do Traco.' }
}
