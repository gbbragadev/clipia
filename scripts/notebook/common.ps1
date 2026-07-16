Set-StrictMode -Version Latest

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Assert-SecretsOutsideRepository {
    param(
        [Parameter(Mandatory = $true)][string]$SecretsPath,
        [Parameter(Mandatory = $true)][string[]]$RepositoryRoots
    )
    $resolved = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $SecretsPath).Path)
    foreach ($root in $RepositoryRoots) {
        if (-not $root) { continue }
        $resolvedRoot = [IO.Path]::GetFullPath($root).TrimEnd('\')
        if ($resolved.Equals($resolvedRoot, [StringComparison]::OrdinalIgnoreCase) -or
            $resolved.StartsWith($resolvedRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw "O arquivo privado precisa ficar fora dos repositorios."
        }
    }
    return $resolved
}

function Get-RequiredConfigValue {
    param(
        [Parameter(Mandatory = $true)][hashtable]$Config,
        [Parameter(Mandatory = $true)][string]$Name
    )
    $value = $Config[$Name]
    if ($null -eq $value -or [string]::IsNullOrWhiteSpace([string]$value)) {
        throw "Configuracao obrigatoria ausente: $Name"
    }
    return $value
}

function ConvertTo-SafeLogData {
    param([hashtable]$Data)
    $safe = [ordered]@{}
    foreach ($entry in $Data.GetEnumerator()) {
        if ($entry.Key -match '(?i)password|secret|token|key|credential|url|connection') {
            $safe[$entry.Key] = '[redacted]'
        } else {
            $safe[$entry.Key] = $entry.Value
        }
    }
    return $safe
}

function Write-StructuredLog {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Event,
        [Parameter(Mandatory = $true)][string]$Outcome,
        [hashtable]$Data = @{}
    )
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Path $parent -Force | Out-Null
    $record = [ordered]@{
        timestamp = (Get-Date).ToUniversalTime().ToString('o')
        event = $Event
        outcome = $Outcome
        data = ConvertTo-SafeLogData -Data $Data
    }
    Add-Content -LiteralPath $Path -Value ($record | ConvertTo-Json -Compress -Depth 4) -Encoding UTF8
}

function ConvertTo-PowerShellLiteral {
    param([Parameter(Mandatory = $true)][string]$Value)
    return "'" + $Value.Replace("'", "''") + "'"
}

function Assert-PathWithin {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Root,
        [string]$Label = 'path'
    )
    $resolvedPath = [IO.Path]::GetFullPath($Path)
    $resolvedRoot = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    if (-not ($resolvedPath.Equals($resolvedRoot, [StringComparison]::OrdinalIgnoreCase) -or
        $resolvedPath.StartsWith($resolvedRoot + '\', [StringComparison]::OrdinalIgnoreCase))) {
        throw "$Label esta fora do diretorio permitido."
    }
    return $resolvedPath
}
