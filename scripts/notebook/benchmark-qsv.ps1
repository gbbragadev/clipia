[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$OutputRoot = 'C:\ProgramData\ClipiaAlwaysOn\benchmarks\qsv',
    [int]$DurationSeconds = 20
)

$ErrorActionPreference = 'Stop'
$ffmpeg = (Get-Command ffmpeg.exe -ErrorAction Stop).Source
$ffprobe = (Get-Command ffprobe.exe -ErrorAction Stop).Source
$run = Join-Path $OutputRoot (Get-Date -Format 'yyyyMMddTHHmmss')
if (-not $PSCmdlet.ShouldProcess($run, 'Executar benchmark libx264 versus h264_qsv')) { return }
New-Item -ItemType Directory -Path $run -Force | Out-Null
$resultPath = Join-Path $run 'result.json'

function Write-BenchmarkResult {
    param([Parameter(Mandatory = $true)][System.Collections.IDictionary]$Result)
    if (-not $Result.Contains('checked_at')) {
        $Result.checked_at = (Get-Date).ToUniversalTime().ToString('o')
    }
    [IO.File]::WriteAllText($resultPath, ($Result | ConvertTo-Json -Depth 6), [Text.UTF8Encoding]::new($false))
    $Result | ConvertTo-Json -Depth 6
}

$encoders = (& $ffmpeg -hide_banner -encoders 2>&1) -join "`n"
if ($encoders -notmatch '\bh264_qsv\b') {
    Write-BenchmarkResult -Result ([ordered]@{
        status = 'complete'; qsv_enabled = $false; reason = 'encoder_unavailable'
    })
    exit 0
}

$subtitle = Join-Path $run 'reference.srt'
$source = Join-Path $run 'reference.mkv'
$x264 = Join-Path $run 'libx264.mp4'
$qsv = Join-Path $run 'h264-qsv.mp4'
[IO.File]::WriteAllText($subtitle, "1`r`n00:00:00,000 --> 00:00:19,500`r`nClipia QSV reference`r`n", [Text.UTF8Encoding]::new($false))

& $ffmpeg -hide_banner -loglevel error -y `
    -f lavfi -i 'testsrc2=size=1280x720:rate=30' `
    -f lavfi -i 'sine=frequency=1000:sample_rate=48000' -i $subtitle `
    -t $DurationSeconds -map 0:v -map 1:a -map 2:s `
    -c:v libx264 -preset ultrafast -crf 12 -c:a pcm_s16le -c:s srt $source
if ($LASTEXITCODE -ne 0) { throw 'Falha ao criar referencia audiovisual.' }

function Invoke-TimedEncode {
    param([string]$Encoder, [string[]]$Options, [string]$Output)
    $watch = [Diagnostics.Stopwatch]::StartNew()
    & $ffmpeg -hide_banner -loglevel error -y -i $source -map 0:v -map 0:a -map 0:s `
        -c:v $Encoder @Options -c:a aac -b:a 160k -c:s mov_text $Output
    $code = $LASTEXITCODE
    $watch.Stop()
    if ($code -ne 0) { throw "Falha no encode $Encoder." }
    return $watch.Elapsed.TotalSeconds
}

function Get-Ssim {
    param([string]$Encoded, [string]$Label)
    $log = Join-Path $run "$Label-ssim.log"
    # FFmpeg writes the SSIM report to stderr even on success. Windows
    # PowerShell remoting promotes native stderr to ErrorRecord; with the
    # script-wide Stop preference that aborted a valid benchmark.
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $ffmpeg -hide_banner -i $Encoded -i $source -lavfi ssim -f null NUL 2> $log
        $ssimExitCode = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $previousErrorActionPreference }
    if ($ssimExitCode -ne 0) { throw "Falha no SSIM $Label." }
    $text = Get-Content -LiteralPath $log -Raw
    $match = [regex]::Match($text, 'All:([0-9.]+)')
    if (-not $match.Success) { throw "SSIM ausente para $Label." }
    return [double]::Parse($match.Groups[1].Value, [Globalization.CultureInfo]::InvariantCulture)
}

function Get-StreamContract {
    param([string]$Path)
    $json = (& $ffprobe -v error -show_entries 'stream=codec_type:format=duration' -of json $Path) -join "`n"
    if ($LASTEXITCODE -ne 0) { throw 'ffprobe falhou.' }
    $probe = $json | ConvertFrom-Json
    $types = @($probe.streams | ForEach-Object { $_.codec_type })
    return [ordered]@{
        video = @($types | Where-Object { $_ -eq 'video' }).Count
        audio = @($types | Where-Object { $_ -eq 'audio' }).Count
        subtitle = @($types | Where-Object { $_ -eq 'subtitle' }).Count
        duration = [double]::Parse([string]$probe.format.duration, [Globalization.CultureInfo]::InvariantCulture)
    }
}

function Get-DecodedAudioHash {
    param([string]$Path, [string]$Label)
    $pcm = Join-Path $run "$Label-audio.pcm"
    & $ffmpeg -hide_banner -loglevel error -y -i $Path -map '0:a:0' `
        -ac 1 -ar 48000 -c:a pcm_s16le -f s16le $pcm
    if ($LASTEXITCODE -ne 0) { throw "Falha ao decodificar audio $Label." }
    return (Get-FileHash -LiteralPath $pcm -Algorithm SHA256).Hash
}

function Get-NormalizedSubtitleHash {
    param([string]$Path, [string]$Label)
    $srt = Join-Path $run "$Label-subtitle.srt"
    & $ffmpeg -hide_banner -loglevel error -y -i $Path -map '0:s:0' -c:s srt -f srt $srt
    if ($LASTEXITCODE -ne 0) { throw "Falha ao extrair legenda $Label." }
    $normalized = (Get-Content -LiteralPath $srt -Raw).Replace("`r`n", "`n").Trim()
    $bytes = [Text.Encoding]::UTF8.GetBytes($normalized)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '') }
    finally { $sha.Dispose() }
}

$x264Seconds = Invoke-TimedEncode -Encoder 'libx264' -Options @('-preset', 'medium', '-crf', '20') -Output $x264
try {
    $qsvSeconds = Invoke-TimedEncode -Encoder 'h264_qsv' -Options @('-global_quality', '20', '-look_ahead', '0') -Output $qsv
} catch {
    Write-BenchmarkResult -Result ([ordered]@{
        status = 'complete'; qsv_enabled = $false; reason = 'encoder_failed'
    })
    exit 0
}
$x264Ssim = Get-Ssim -Encoded $x264 -Label 'libx264'
$qsvSsim = Get-Ssim -Encoded $qsv -Label 'qsv'
$x264Contract = Get-StreamContract -Path $x264
$qsvContract = Get-StreamContract -Path $qsv
$x264AudioHash = Get-DecodedAudioHash -Path $x264 -Label 'libx264'
$qsvAudioHash = Get-DecodedAudioHash -Path $qsv -Label 'qsv'
$x264SubtitleHash = Get-NormalizedSubtitleHash -Path $x264 -Label 'libx264'
$qsvSubtitleHash = Get-NormalizedSubtitleHash -Path $qsv -Label 'qsv'
$speedGain = if ($x264Seconds -gt 0) { 1.0 - ($qsvSeconds / $x264Seconds) } else { 0.0 }
$streamsMatch = $x264Contract.video -eq 1 -and $qsvContract.video -eq 1 -and `
    $x264Contract.audio -eq 1 -and $qsvContract.audio -eq 1 -and `
    $x264Contract.subtitle -eq 1 -and $qsvContract.subtitle -eq 1 -and `
    [math]::Abs($x264Contract.duration - $qsvContract.duration) -le 0.25
$visualMatch = $qsvSsim -ge ($x264Ssim - 0.01)
$audioMatch = $x264AudioHash -eq $qsvAudioHash
$subtitleMatch = $x264SubtitleHash -eq $qsvSubtitleHash
$enabled = $speedGain -ge 0.30 -and $streamsMatch -and $visualMatch -and $audioMatch -and $subtitleMatch

$result = [ordered]@{
    status = 'complete'
    qsv_enabled = $enabled
    threshold_speed_gain = 0.30
    speed_gain = [math]::Round($speedGain, 4)
    seconds = @{ libx264 = [math]::Round($x264Seconds, 3); h264_qsv = [math]::Round($qsvSeconds, 3) }
    ssim = @{ libx264 = $x264Ssim; h264_qsv = $qsvSsim }
    streams_match = $streamsMatch
    visual_match = $visualMatch
    audio_content_match = $audioMatch
    subtitle_content_and_timing_match = $subtitleMatch
    checked_at = (Get-Date).ToUniversalTime().ToString('o')
}
Write-BenchmarkResult -Result $result
