[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [switch]$AllowRenderTest
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repositoryRoot)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets
$smoke = $config.Smoke
if ($smoke -isnot [hashtable]) { throw 'Secao Smoke obrigatoria no PSD1 privado.' }
$serviceAccount = [string](Get-RequiredConfigValue -Config $config -Name 'ServiceAccount')
$taskPrefix = if ($config.ContainsKey('TaskPrefix') -and $config['TaskPrefix']) {
    [string]$config['TaskPrefix']
} else {
    'AlwaysOn'
}
$results = [System.Collections.Generic.List[object]]::new()
$lastBoot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime

function Add-Result([string]$Name, [bool]$Passed, [string]$Detail) {
    $results.Add([ordered]@{ name = $Name; passed = $Passed; detail = $Detail })
}

function Test-Http {
    param(
        [string]$Name,
        [string]$Url,
        [int]$ExpectedStatus = 200,
        [string]$ExpectedBodyValue
    )
    $detail = 'request-failed'
    foreach ($httpAttempt in 1..2) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 15 `
                -MaximumRedirection 0 -ErrorAction Stop
            $passed = $response.StatusCode -eq $ExpectedStatus
            if ($passed -and $ExpectedBodyValue) {
                $payload = $response.Content | ConvertFrom-Json -ErrorAction Stop
                $passed = $payload.status -eq $ExpectedBodyValue
            }
            $detail = $(if ($passed) { 'ok' } else { 'unexpected-response' })
        } catch {
            $status = 0
            if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode }
            $passed = $status -eq $ExpectedStatus
            $detail = $(if ($passed) { 'ok' } else { 'request-failed' })
        }
        if ($passed) {
            Add-Result $Name $true 'ok'
            return
        }
        # /health/deep caches its payload for 10 seconds; a retry inside that
        # window would only read the same transient Celery sample again.
        if ($httpAttempt -lt 2) { Start-Sleep -Seconds 11 }
    }
    Add-Result $Name $false $detail
}

$requiredTasks = @('Data', 'Clipia-API', 'Clipia-Control', 'Clipia-Dispatch', 'Clipia-RenderNotebook', 'Clipia-Frontend', 'Traco-Stack', 'StatusPage', 'Ops-Companion', 'Cloudflared')
foreach ($name in $requiredTasks) {
    $task = Get-ScheduledTask -TaskName "$taskPrefix-$name" -ErrorAction SilentlyContinue
    $info = if ($task) { Get-ScheduledTaskInfo -TaskName "$taskPrefix-$name" -ErrorAction SilentlyContinue } else { $null }
    $valid = $null -ne $task -and $task.State -ne 'Disabled' -and
        $task.Principal.UserId -match [regex]::Escape($serviceAccount) -and $task.Principal.LogonType -eq 'Password' -and
        $null -ne $info -and $info.LastRunTime -ge $lastBoot -and $info.LastTaskResult -in @(0, 267009)
    Add-Result "task-$name" $valid $(if ($valid) { 'ran-since-boot-no-login' } else { 'not-proven-after-boot' })
}

Test-Http -Name 'clipia-deep' -Url ([string]$smoke.ClipiaDeepUrl) -ExpectedStatus 200 -ExpectedBodyValue 'healthy'
Test-Http -Name 'traco-landing' -Url ([string]$smoke.TracoLandingUrl) -ExpectedStatus 200
Test-Http -Name 'traco-app' -Url ([string]$smoke.TracoAppUrl) -ExpectedStatus 200
Test-Http -Name 'traco-deep' -Url ([string]$smoke.TracoDeepUrl) -ExpectedStatus 200 -ExpectedBodyValue 'healthy'
Test-Http -Name 'status-page' -Url ([string]$smoke.StatusHealthUrl) -ExpectedStatus 200 -ExpectedBodyValue 'ok'
if ($AllowRenderTest) {
    Test-Http -Name 'desktop-offline' -Url ([string]$smoke.DesktopFallbackUrl) `
        -ExpectedStatus 503 -ExpectedBodyValue 'unhealthy'
} else {
    Test-Http -Name 'desktop-heartbeat' -Url ([string]$smoke.DesktopFallbackUrl) `
        -ExpectedStatus 200 -ExpectedBodyValue 'healthy'
}
Test-Http -Name 'backup-and-restore-age' -Url ([string]$smoke.BackupHealthUrl) -ExpectedStatus 200 -ExpectedBodyValue 'healthy'
Test-Http -Name 'disk-companion' -Url ([string]$smoke.DiskHealthUrl) -ExpectedStatus 200 -ExpectedBodyValue 'healthy'

$kindlePassed = $false
$kindleDetail = 'request-failed'
foreach ($kindleAttempt in 1..2) {
    try {
        $kindle = Invoke-WebRequest -UseBasicParsing -Uri ([string]$smoke.LocalKindleUrl) -TimeoutSec 10
        $forbidden = @(
            @('http://', 'https://', '127.0.0.1', '100.64.', 'token', '/api/', 'raw-error') |
                Where-Object { $kindle.Content.Contains($_) }
        )
        if ($forbidden.Count -gt 0) {
            $kindleDetail = 'forbidden-content'
            break
        }
        $kindlePassed = $kindle.StatusCode -eq 200
        $kindleDetail = $(if ($kindlePassed) { 'ok' } else { 'unexpected-response' })
        if ($kindlePassed) { break }
    } catch {
        $kindleDetail = 'request-failed'
    }
    if ($kindleAttempt -lt 2) { Start-Sleep -Seconds 1 }
}
Add-Result 'kindle-local' $kindlePassed $kindleDetail

$PublicStatusUrl = ([string]$smoke.PublicStatusUrl).TrimEnd('/')
Test-Http -Name 'kindle-public-denied' -Url "$PublicStatusUrl/kindle" -ExpectedStatus 404
foreach ($external in @($smoke.ExternalUrls)) {
    Test-Http -Name ("external-" + [string]$external.Name) -Url ([string]$external.Url) -ExpectedStatus 200
}

$systemDrive = Get-PSDrive -Name ([IO.Path]::GetPathRoot($repositoryRoot).TrimEnd('\').TrimEnd(':'))
$reserveOk = $systemDrive.Free -ge 150GB
Add-Result 'disk-reserve' $reserveOk $(if ($reserveOk) { 'ok' } else { 'below-150-gib' })

if ($smoke.LoginUrl -and $smoke.SmokeUserEmail -and $smoke.SmokeUserPassword) {
    try {
        $body = @{ email = [string]$smoke.SmokeUserEmail; password = [string]$smoke.SmokeUserPassword } | ConvertTo-Json
        $login = Invoke-WebRequest -UseBasicParsing -Uri ([string]$smoke.LoginUrl) -Method Post `
            -ContentType 'application/json' -Body $body -TimeoutSec 15
        Add-Result 'clipia-login' ($login.StatusCode -eq 200) $(if ($login.StatusCode -eq 200) { 'ok' } else { 'rejected' })
    } catch { Add-Result 'clipia-login' $false 'request-failed' }
} else {
    Add-Result 'clipia-login' $false 'credentials-not-configured'
}

if ($AllowRenderTest) {
    $renderScript = [string](Get-RequiredConfigValue -Config $smoke -Name 'FallbackSmokeScript')
    $credentialPath = [string](Get-RequiredConfigValue -Config $smoke -Name 'RenderCredentialPath')
    if ($PSCmdlet.ShouldProcess('Clipia WoL timeout e fallback CPU', 'Executar cadeia que pode consumir credito de teste')) {
        & $renderScript -CredentialPath $credentialPath -SecretsPath $resolvedSecrets -ExpectedInitialTarget desktop `
            -ExpectedFallbackTarget notebook -RequireWolTimeout -SmallFixture
        Add-Result 'render-wol-fallback' ($LASTEXITCODE -eq 0) $(if ($LASTEXITCODE -eq 0) { 'ok' } else { 'failed' })
    }
} else {
    Add-Result 'render-wol-fallback' $true 'skipped-read-only'
}

$passed = @($results | Where-Object { -not $_.passed }).Count -eq 0
[ordered]@{
    status = if ($passed) { 'passed' } else { 'failed' }
    checked_at = (Get-Date).ToUniversalTime().ToString('o')
    results = $results
} | ConvertTo-Json -Depth 5
if (-not $passed) { exit 1 }
