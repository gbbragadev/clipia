[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InputPath,

    [string]$OutputDirectory = (Join-Path (Get-Location) 'storage\qsv-benchmark'),
    [string]$ResultPath = '',
    [string]$FfmpegPath = 'ffmpeg',
    [string]$FfprobePath = 'ffprobe'
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $InputPath -PathType Leaf)) {
    throw "Reference input does not exist: $InputPath"
}

$resolvedInput = (Resolve-Path -LiteralPath $InputPath).Path
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
$resolvedOutputDirectory = (Resolve-Path -LiteralPath $OutputDirectory).Path
if (-not $ResultPath) {
    $ResultPath = Join-Path $resolvedOutputDirectory 'benchmark-result.json'
}

$commonRenderArguments = @(
    '-hide_banner',
    '-y',
    '-map', '0:v:0',
    '-map', '0:a?',
    '-b:v', '6M',
    '-maxrate', '8M',
    '-bufsize', '12M',
    '-c:a', 'aac',
    '-b:a', '192k',
    '-movflags', '+faststart'
)

function Invoke-ReferenceRender {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Codec,

        [Parameter(Mandatory = $true)]
        [string]$OutputPath
    )

    $timer = [System.Diagnostics.Stopwatch]::StartNew()
    $exitCode = -1
    $errorMessage = $null
    try {
        & $FfmpegPath '-i' $resolvedInput @commonRenderArguments '-c:v' $Codec $OutputPath *> $null
        $exitCode = $LASTEXITCODE
    } catch {
        $errorMessage = $_.Exception.Message
    } finally {
        $timer.Stop()
    }

    $outputExists = Test-Path -LiteralPath $OutputPath -PathType Leaf
    $outputSize = if ($outputExists) { (Get-Item -LiteralPath $OutputPath).Length } else { 0 }
    $probeMetadata = $null
    $probeExitCode = -1
    if ($exitCode -eq 0 -and $outputSize -gt 0) {
        try {
            $probeJson = & $FfprobePath '-v' 'error' '-show_streams' '-show_format' '-of' 'json' $OutputPath 2>$null
            $probeExitCode = $LASTEXITCODE
            if ($probeExitCode -eq 0) {
                $probeMetadata = ($probeJson -join [Environment]::NewLine) | ConvertFrom-Json
            }
        } catch {
            $errorMessage = $_.Exception.Message
        }
    }

    $succeeded = $exitCode -eq 0 -and $outputSize -gt 0 -and $probeExitCode -eq 0
    [ordered]@{
        codec = $Codec
        succeeded = $succeeded
        exitCode = $exitCode
        durationSeconds = [Math]::Round($timer.Elapsed.TotalSeconds, 3)
        outputPath = $OutputPath
        sizeBytes = $outputSize
        sha256 = if ($succeeded) { (Get-FileHash -LiteralPath $OutputPath -Algorithm SHA256).Hash.ToLowerInvariant() } else { $null }
        probe = $probeMetadata
        error = $errorMessage
    }
}

$libx264Path = Join-Path $resolvedOutputDirectory 'reference-libx264.mp4'
$qsvPath = Join-Path $resolvedOutputDirectory 'reference-h264-qsv.mp4'
$libx264 = Invoke-ReferenceRender -Codec 'libx264' -OutputPath $libx264Path
$qsv = Invoke-ReferenceRender -Codec 'h264_qsv' -OutputPath $qsvPath

$speedupPercent = $null
if ($libx264.succeeded -and $qsv.succeeded -and $libx264.durationSeconds -gt 0) {
    $speedupPercent = [Math]::Round(
        (($libx264.durationSeconds - $qsv.durationSeconds) / $libx264.durationSeconds) * 100,
        2
    )
}
$qualifiedForReview = $null -ne $speedupPercent -and $speedupPercent -ge 30

$result = [ordered]@{
    schemaVersion = 1
    generatedAt = [DateTimeOffset]::UtcNow.ToString('o')
    inputPath = $resolvedInput
    equivalentRenderSettings = $commonRenderArguments
    libx264 = $libx264
    h264_qsv = $qsv
    speedupPercent = $speedupPercent
    qualifiedForReview = $qualifiedForReview
    productionConfigurationChanged = $false
}

$result | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $ResultPath -Encoding UTF8
Write-Output "Benchmark result: $ResultPath"

if (-not $libx264.succeeded -or -not $qsv.succeeded) {
    throw 'One or more reference renders failed validation; QSV remains disabled.'
}
