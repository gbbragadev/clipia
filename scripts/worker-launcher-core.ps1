function Merge-WorkerAttemptLog {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$AttemptPath,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath
    )

    if (-not (Test-Path -LiteralPath $AttemptPath -PathType Leaf)) {
        return
    }

    $source = $null
    $destination = $null
    try {
        $source = [System.IO.File]::Open(
            $AttemptPath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite
        )
        $destination = [System.IO.File]::Open(
            $DestinationPath,
            [System.IO.FileMode]::Append,
            [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::ReadWrite
        )
        $source.CopyTo($destination)
    } finally {
        if ($null -ne $destination) {
            $destination.Dispose()
        }
        if ($null -ne $source) {
            $source.Dispose()
        }
    }

    Remove-Item -LiteralPath $AttemptPath -Force
}
