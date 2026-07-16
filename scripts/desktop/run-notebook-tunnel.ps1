[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$ConfigPath)

$ErrorActionPreference = 'Stop'
$config = Import-PowerShellDataFile -LiteralPath $ConfigPath
foreach ($key in @('SshHost', 'SshUser', 'SshKeyPath', 'RuntimePath')) {
    if ([string]::IsNullOrWhiteSpace([string]$config[$key])) { throw "Configuracao ausente: $key" }
}
$ssh = (Get-Command ssh.exe -ErrorAction Stop).Source
$runtime = [IO.Path]::GetFullPath([string]$config.RuntimePath)
$logRoot = Join-Path $runtime 'logs'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
$logPath = Join-Path $logRoot 'notebook-tunnel.log'

$sshArguments = @(
    '-N', '-T',
    '-o', 'BatchMode=yes',
    '-o', 'ExitOnForwardFailure=yes',
    '-o', 'ServerAliveInterval=15',
    '-o', 'ServerAliveCountMax=3',
    '-o', 'ConnectTimeout=8',
    '-i', [IO.Path]::GetFullPath([string]$config.SshKeyPath),
    '-L', '127.0.0.1:15435:127.0.0.1:5435',
    '-L', '127.0.0.1:16382:127.0.0.1:6382',
    '-L', '127.0.0.1:18005:127.0.0.1:8005',
    ("{0}@{1}" -f [string]$config.SshUser, [string]$config.SshHost)
)

while ($true) {
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) iniciando tunnel privado"
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $ssh @sshArguments 2>> $logPath
        $exitCode = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $previousErrorActionPreference }
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) tunnel encerrou exit=$exitCode; retry=5s"
    Start-Sleep -Seconds 5
}
