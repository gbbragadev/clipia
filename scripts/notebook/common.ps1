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

function Assert-NotPlaceholder {
    param(
        [Parameter(Mandatory = $true)][string]$Value,
        [Parameter(Mandatory = $true)][string]$Name
    )
    if ([string]::IsNullOrWhiteSpace($Value) -or
        $Value -match '(?i)CHANGE_ME|example\.com|troque[-_ ]|placeholder') {
        throw "Configuracao privada nao substituida: $Name"
    }
    return $Value
}

function Initialize-AlwaysOnLsaRights {
    if (-not ('AlwaysOnLsaRights' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;

public static class AlwaysOnLsaRights {
    [StructLayout(LayoutKind.Sequential)]
    private struct LSA_OBJECT_ATTRIBUTES {
        public UInt32 Length;
        public IntPtr RootDirectory;
        public IntPtr ObjectName;
        public UInt32 Attributes;
        public IntPtr SecurityDescriptor;
        public IntPtr SecurityQualityOfService;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct LSA_UNICODE_STRING {
        public UInt16 Length;
        public UInt16 MaximumLength;
        public IntPtr Buffer;
    }

    [DllImport("advapi32.dll")]
    private static extern UInt32 LsaOpenPolicy(IntPtr systemName,
        ref LSA_OBJECT_ATTRIBUTES objectAttributes, UInt32 desiredAccess, out IntPtr policyHandle);
    [DllImport("advapi32.dll")]
    private static extern UInt32 LsaAddAccountRights(IntPtr policyHandle, byte[] accountSid,
        LSA_UNICODE_STRING[] userRights, UInt32 countOfRights);
    [DllImport("advapi32.dll")]
    private static extern UInt32 LsaRemoveAccountRights(IntPtr policyHandle, byte[] accountSid,
        bool allRights, LSA_UNICODE_STRING[] userRights, UInt32 countOfRights);
    [DllImport("advapi32.dll")]
    private static extern UInt32 LsaNtStatusToWinError(UInt32 status);
    [DllImport("advapi32.dll")]
    private static extern UInt32 LsaClose(IntPtr policyHandle);

    public static void Add(string sidValue, string[] rights) {
        Change(sidValue, rights, false);
    }

    public static void Remove(string sidValue, string[] rights) {
        Change(sidValue, rights, true);
    }

    private static void Change(string sidValue, string[] rights, bool remove) {
        var sid = new SecurityIdentifier(sidValue);
        var sidBytes = new byte[sid.BinaryLength];
        sid.GetBinaryForm(sidBytes, 0);
        var attributes = new LSA_OBJECT_ATTRIBUTES();
        attributes.Length = (UInt32)Marshal.SizeOf(typeof(LSA_OBJECT_ATTRIBUTES));
        IntPtr handle;
        // LsaAddAccountRights creates the account's policy object on first use.
        // The handle therefore needs POLICY_LOOKUP_NAMES | POLICY_CREATE_ACCOUNT.
        UInt32 status = LsaOpenPolicy(IntPtr.Zero, ref attributes, 0x00000810, out handle);
        if (status != 0) throw new Win32Exception((int)LsaNtStatusToWinError(status));
        var values = new LSA_UNICODE_STRING[rights.Length];
        try {
            for (int i = 0; i < rights.Length; i++) {
                values[i].Buffer = Marshal.StringToHGlobalUni(rights[i]);
                values[i].Length = (UInt16)(rights[i].Length * 2);
                values[i].MaximumLength = (UInt16)((rights[i].Length + 1) * 2);
            }
            status = remove
                ? LsaRemoveAccountRights(handle, sidBytes, false, values, (UInt32)values.Length)
                : LsaAddAccountRights(handle, sidBytes, values, (UInt32)values.Length);
            UInt32 winError = LsaNtStatusToWinError(status);
            if (status != 0 && !(remove && winError == 2)) throw new Win32Exception((int)winError);
        } finally {
            foreach (var value in values) if (value.Buffer != IntPtr.Zero) Marshal.FreeHGlobal(value.Buffer);
            LsaClose(handle);
        }
    }
}
'@
    }
}

function Add-DenyInteractiveLogonRights {
    param([Parameter(Mandatory = $true)][string]$AccountName)
    Initialize-AlwaysOnLsaRights
    $sid = ([Security.Principal.NTAccount]$AccountName).Translate(
        [Security.Principal.SecurityIdentifier]
    ).Value
    [AlwaysOnLsaRights]::Add($sid, @('SeDenyInteractiveLogonRight', 'SeDenyRemoteInteractiveLogonRight'))
}

function Add-BatchLogonRight {
    param([Parameter(Mandatory = $true)][string]$AccountName)
    Initialize-AlwaysOnLsaRights
    $sid = ([Security.Principal.NTAccount]$AccountName).Translate(
        [Security.Principal.SecurityIdentifier]
    ).Value
    [AlwaysOnLsaRights]::Add($sid, @('SeBatchLogonRight'))
}

function Remove-DenyInteractiveLogonRights {
    param([Parameter(Mandatory = $true)][string]$AccountName)
    Initialize-AlwaysOnLsaRights
    $sid = ([Security.Principal.NTAccount]$AccountName).Translate(
        [Security.Principal.SecurityIdentifier]
    ).Value
    [AlwaysOnLsaRights]::Remove($sid, @('SeDenyInteractiveLogonRight', 'SeDenyRemoteInteractiveLogonRight'))
}

function Get-DirectoryAclResetPlan {
    param([Parameter(Mandatory = $true)][string]$Path)

    $root = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if (-not $root.PSIsContainer) {
        throw 'A raiz da arvore de ACL precisa ser um diretorio.'
    }
    if (($root.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw 'A raiz da arvore de ACL nao pode ser um reparse point.'
    }

    # icacls /T /L ainda atravessa junctions de diretorio no Windows. Primeiro
    # indexamos somente diretorios fisicos, sem recursao do provider, e depois
    # usamos /T apenas nas subarvores comprovadamente livres de reparse points.
    # Assim o custo continua proporcional a subarvores, nao a um processo por
    # arquivo, e junctions quebrados nunca precisam ser resolvidos.
    $nodes = @{}
    $directoryOrder = New-Object 'Collections.Generic.List[string]'
    $pending = New-Object 'Collections.Generic.Stack[string]'
    $pending.Push($root.FullName)

    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        $physicalDirectories = New-Object 'Collections.Generic.List[string]'
        $hasDirectReparsePoint = $false
        $childCount = 0

        foreach ($child in @(Get-ChildItem -LiteralPath $directory -Force -ErrorAction Stop)) {
            $childCount++
            if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                $hasDirectReparsePoint = $true
                continue
            }
            if ($child.PSIsContainer) {
                $physicalDirectories.Add($child.FullName)
                $pending.Push($child.FullName)
            }
        }

        $nodes[$directory] = [pscustomobject]@{
            PhysicalDirectories = $physicalDirectories
            HasDirectReparsePoint = $hasDirectReparsePoint
            ContainsReparsePoint = $false
            ChildCount = $childCount
        }
        $directoryOrder.Add($directory)
    }

    for ($index = $directoryOrder.Count - 1; $index -ge 0; $index--) {
        $directory = $directoryOrder[$index]
        $node = $nodes[$directory]
        $containsReparsePoint = $node.HasDirectReparsePoint
        foreach ($childDirectory in $node.PhysicalDirectories) {
            if ($nodes[$childDirectory].ContainsReparsePoint) {
                $containsReparsePoint = $true
                break
            }
        }
        $node.ContainsReparsePoint = $containsReparsePoint
    }

    $plan = New-Object 'Collections.Generic.List[object]'
    if ($nodes[$root.FullName].ChildCount -eq 0) {
        return $plan
    }
    if (-not $nodes[$root.FullName].ContainsReparsePoint) {
        $plan.Add([pscustomobject]@{ Target = (Join-Path $root.FullName '*'); Recursive = $true })
        return $plan
    }

    $pending.Push($root.FullName)
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        $node = $nodes[$directory]
        if ($node.ChildCount -gt 0) {
            # Sem /T: restaura todos os filhos imediatos e opera no proprio link
            # por causa de /L, sem abrir o destino de junctions ou symlinks.
            $plan.Add([pscustomobject]@{ Target = (Join-Path $directory '*'); Recursive = $false })
        }
        foreach ($childDirectory in $node.PhysicalDirectories) {
            if ($nodes[$childDirectory].ContainsReparsePoint) {
                $pending.Push($childDirectory)
            } else {
                # A subarvore foi examinada inteira e nao contem reparse point;
                # uma unica chamada recursiva e segura e evita icacls por arquivo.
                $plan.Add([pscustomobject]@{ Target = $childDirectory; Recursive = $true })
            }
        }
    }
    return $plan
}

function Reset-DirectoryChildrenAcl {
    param([Parameter(Mandatory = $true)][string]$Path)

    foreach ($operation in @(Get-DirectoryAclResetPlan -Path $Path)) {
        $arguments = @($operation.Target, '/reset')
        if ($operation.Recursive) { $arguments += '/T' }
        $arguments += @('/C', '/L', '/Q')
        & icacls.exe @arguments | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Falha ao restaurar a heranca da arvore de diretorios em $($operation.Target)."
        }
    }
}

function Grant-DirectoryTreeAccess {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ServicePrincipal,
        [Parameter(Mandatory = $true)][ValidateSet('F', 'M', 'RX')][string]$ServiceRights
    )
    & icacls.exe $Path /grant:r "${ServicePrincipal}:(OI)(CI)($ServiceRights)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao conceder acesso na raiz da arvore.' }
}

function Set-PrivateDirectoryTreeAcl {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ServicePrincipal,
        [Parameter(Mandatory = $true)][ValidateSet('F', 'M', 'RX')][string]$ServiceRights
    )
    & icacls.exe $Path /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)(F)' `
        '*S-1-5-32-544:(OI)(CI)(F)' "${ServicePrincipal}:(OI)(CI)($ServiceRights)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao proteger a raiz da arvore.' }
    Reset-DirectoryChildrenAcl -Path $Path
}

function Set-PrivateFileAcl {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ServicePrincipal
    )
    & icacls.exe $Path /inheritance:r /grant:r '*S-1-5-18:(F)' '*S-1-5-32-544:(F)' `
        "${ServicePrincipal}:(R)" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Falha ao restringir arquivo privado.' }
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
