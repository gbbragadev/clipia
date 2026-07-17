param(
    [string]$Root = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Continue"
$frontendRoot = Join-Path $Root "frontend"
$pointer = Join-Path $Root "storage\frontend-active-build.txt"
$runtimeRoot = if ($env:SERVICE_RUNTIME_DIR) {
    Join-Path $env:SERVICE_RUNTIME_DIR "clipia"
} else {
    Join-Path $Root "storage"
}
$logPath = Join-Path $runtimeRoot "frontend.log"
New-Item -ItemType Directory -Path (Split-Path -Parent $logPath) -Force | Out-Null
. (Join-Path $PSScriptRoot "_frontend-standalone-runtime.ps1")

while ($true) {
    $activeDistDir = ".next"
    if (Test-Path -LiteralPath $pointer) {
        $activeDistDir = (Get-Content -LiteralPath $pointer -Raw).Trim()
    }

    try {
        $runtime = Prepare-FrontendStandaloneRuntime -FrontendRoot $frontendRoot -DistDir $activeDistDir
        Set-Location $runtime.WorkingDirectory
        $env:PORT = "3003"
        $env:HOSTNAME = "127.0.0.1"
        & node.exe $runtime.ServerPath *>&1 | Out-File -Append -Encoding utf8 $logPath
    } catch {
        Add-Content -Path $logPath -Value "$(Get-Date -Format o) Frontend launcher rejected build: $($_.Exception.Message)"
    }

    Add-Content -Path $logPath -Value "$(Get-Date -Format o) Frontend exited. Retrying pointer in 5s..."
    Start-Sleep -Seconds 5
}
