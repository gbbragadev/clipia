[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [string]$DistroName = 'ClipiaServices',
    [ValidateSet('StartRuntime', 'StartRestore', 'StopRestore')]
    [string]$Mode = 'StartRuntime'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$unvalidatedSecrets = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $SecretsPath).Path)
$config = Import-PowerShellDataFile -LiteralPath $unvalidatedSecrets
$clipiaRoot = [string](Get-RequiredConfigValue -Config $config -Name 'ClipiaRoot')
$tracoRoot = [string](Get-RequiredConfigValue -Config $config -Name 'TracoRoot')
$statusRoot = [string](Get-RequiredConfigValue -Config $config -Name 'StatusPageRoot')
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $unvalidatedSecrets `
    -RepositoryRoots @($clipiaRoot, $tracoRoot, $statusRoot)
$dockerEnvPath = [string](Get-RequiredConfigValue -Config $config -Name 'DockerEnvPath')
$dockerEnvPath = Assert-SecretsOutsideRepository -SecretsPath $dockerEnvPath `
    -RepositoryRoots @($clipiaRoot, $tracoRoot, $statusRoot)

foreach ($path in @($dockerEnvPath, (Join-Path $clipiaRoot 'docker-compose.yml'), (Join-Path $tracoRoot 'infra\docker-compose.yml'))) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Arquivo operacional ausente." }
}
if (Select-String -LiteralPath $dockerEnvPath -Pattern '(?i)CHANGE_ME|placeholder' -Quiet) {
    throw 'DockerEnvPath ainda contem valores de exemplo.'
}

function Convert-WslPath([string]$Path) {
    $value = (& wsl.exe -d $DistroName --exec wslpath -a ([IO.Path]::GetFullPath($Path)) | Select-Object -Last 1)
    if ($LASTEXITCODE -ne 0 -or -not $value) { throw 'Falha ao converter caminho para o WSL.' }
    return $value.Trim()
}

$linuxEnv = Convert-WslPath $dockerEnvPath
$clipiaCompose = Convert-WslPath (Join-Path $clipiaRoot 'docker-compose.yml')
$tracoCompose = Convert-WslPath (Join-Path $tracoRoot 'infra\docker-compose.yml')
if ($Mode -eq 'StartRestore') {
    if ($PSCmdlet.ShouldProcess('Restore PostgreSQL isolado', 'Iniciar container temporario')) {
        & wsl.exe -d $DistroName --exec docker compose --env-file $linuxEnv -f $clipiaCompose `
            up -d --wait restore-postgres
        if ($LASTEXITCODE -ne 0) { throw 'Falha ao iniciar PostgreSQL isolado de restore.' }
    }
    return
}
if ($Mode -eq 'StopRestore') {
    if ($PSCmdlet.ShouldProcess('Restore PostgreSQL isolado', 'Parar container temporario')) {
        & wsl.exe -d $DistroName --exec docker compose --env-file $linuxEnv -f $clipiaCompose `
            stop restore-postgres
        if ($LASTEXITCODE -ne 0) { throw 'Falha ao parar PostgreSQL isolado de restore.' }
    }
    return
}
if ($PSCmdlet.ShouldProcess('Clipia PostgreSQL/Redis', 'Iniciar containers no Docker Engine WSL')) {
    & wsl.exe -d $DistroName --exec docker compose --env-file $linuxEnv -f $clipiaCompose up -d postgres redis
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao iniciar os dados do Clipia.' }
}
if ($PSCmdlet.ShouldProcess('Traco PostgreSQL', 'Iniciar container no Docker Engine WSL')) {
    & wsl.exe -d $DistroName --exec docker compose --env-file $linuxEnv -f $tracoCompose up -d db
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao iniciar os dados do Traco.' }
}
if ($PSCmdlet.ShouldProcess($DistroName, 'Manter WSL ativo enquanto Docker estiver saudavel')) {
    & wsl.exe -d $DistroName -u root --exec bash -lc `
        'while systemctl is-active --quiet docker; do sleep 30; done; exit 1'
    if ($LASTEXITCODE -ne 0) { throw 'Docker Engine ficou inativo durante o keepalive do WSL.' }
    throw 'Keepalive do WSL encerrou inesperadamente.'
}
