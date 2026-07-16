[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$CredentialPath,
    [Parameter(Mandatory = $true)][string]$SecretsPath,
    [ValidateSet('desktop')][string]$ExpectedInitialTarget = 'desktop',
    [ValidateSet('notebook')][string]$ExpectedFallbackTarget = 'notebook',
    [switch]$RequireWolTimeout,
    [switch]$SmallFixture,
    [int]$CompletionTimeoutSeconds = 1800
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$resolvedSecrets = Assert-SecretsOutsideRepository -SecretsPath $SecretsPath -RepositoryRoots @($repositoryRoot)
$resolvedCredential = Assert-SecretsOutsideRepository -SecretsPath $CredentialPath -RepositoryRoots @($repositoryRoot)
$config = Import-PowerShellDataFile -LiteralPath $resolvedSecrets
$credential = Get-Content -LiteralPath $resolvedCredential -Raw | ConvertFrom-Json

foreach ($name in @('email', 'password')) {
    $value = [string]$credential.$name
    [void](Assert-NotPlaceholder -Value $value -Name "RenderCredential.$name")
}
$apiRoot = if ($credential.base_url) { [string]$credential.base_url } else { 'http://127.0.0.1:8005/api/v1' }
$apiRoot = $apiRoot.TrimEnd('/')
if (-not [Uri]::IsWellFormedUriString($apiRoot, [UriKind]::Absolute)) { throw 'RenderCredential.base_url invalida.' }
$wolMac = [string](Get-RequiredConfigValue -Config $config.Environment -Name 'DESKTOP_WOL_MAC')
$wolBroadcast = [string](Get-RequiredConfigValue -Config $config.Environment -Name 'DESKTOP_WOL_BROADCAST')
$wakeTimeout = [double]([string](Get-RequiredConfigValue -Config $config.Environment -Name 'DESKTOP_WAKE_TIMEOUT_SECONDS'))
if ($ExpectedInitialTarget -eq 'desktop') {
    if ($wolMac -notmatch '^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$') { throw 'DESKTOP_WOL_MAC invalida.' }
    if ($wolBroadcast -notmatch '^\d{1,3}(?:\.\d{1,3}){3}$') { throw 'DESKTOP_WOL_BROADCAST invalido.' }
    try {
        Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8090/health/desktop' `
            -TimeoutSec 5 -ErrorAction Stop | Out-Null
        throw 'O desktop esta online; o smoke de fallback exige heartbeat ausente.'
    } catch {
        $statusCode = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 0 }
        if ($statusCode -ne 503) { throw }
    }
}

function Invoke-ApiJson {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [ValidateSet('Get', 'Post')][string]$Method = 'Get',
        [hashtable]$Headers = @{},
        [object]$Body
    )
    $parameters = @{
        Uri = "$apiRoot/$($Path.TrimStart('/'))"
        Method = $Method
        Headers = $Headers
        TimeoutSec = 240
        UseBasicParsing = $true
        ErrorAction = 'Stop'
    }
    if ($null -ne $Body) {
        $parameters.ContentType = 'application/json'
        $parameters.Body = $Body | ConvertTo-Json -Depth 12 -Compress
    }
    $response = Invoke-WebRequest @parameters
    return $response.Content | ConvertFrom-Json
}

$login = Invoke-ApiJson -Path 'auth/login' -Method Post -Body @{
    email = [string]$credential.email
    password = [string]$credential.password
}
$token = [string]$login.access_token
[void](Assert-NotPlaceholder -Value $token -Name 'RenderCredential.access_token')
$headers = @{ Authorization = "Bearer $token" }
$before = Invoke-ApiJson -Path 'auth/me' -Headers $headers

$payload = if ($credential.generation_payload) {
    $credential.generation_payload
} else {
    @{
        topic = 'Teste operacional do fallback CPU no notebook Clipia'
        style = 'educational'
        duration_target = 15
        template_id = 'stock_narration'
        voice_provider = 'edge'
        sfx_enabled = $false
        music_enabled = $false
        custom_script = @{
            narration = 'Este e um teste curto do caminho de renderizacao de emergencia do Clipia.'
            scenes = @(
                @{
                    text = 'Teste curto do fallback de renderizacao no notebook.'
                    visual_hint = 'computer server monitoring dashboard'
                    keywords_en = @('computer', 'server', 'monitoring')
                    duration = 15
                }
            )
        }
    }
}

if (-not $PSCmdlet.ShouldProcess('Conta de smoke Clipia', 'Consumir um credito de teste e executar render pequeno')) {
    return
}
$watch = [Diagnostics.Stopwatch]::StartNew()
$job = Invoke-ApiJson -Path 'generate' -Method Post -Headers $headers -Body $payload
$watch.Stop()
$jobId = [string]$job.job_id
if ($jobId -notmatch '^[0-9a-fA-F-]{36}$') { throw 'API nao retornou job_id valido.' }

$clipiaRoot = [string](Get-RequiredConfigValue -Config $config -Name 'ClipiaRoot')
$python = Join-Path $clipiaRoot '.venv312\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Python operacional do Clipia ausente.' }
$env:DATABASE_URL = [string](Get-RequiredConfigValue -Config $config.Environment -Name 'DATABASE_URL')
$env:PYTHONDONTWRITEBYTECODE = '1'
$dispatchRaw = (& $python (Join-Path $PSScriptRoot 'inspect_render_smoke.py') $jobId) -join "`n"
if ($LASTEXITCODE -ne 0) { throw 'Nao foi possivel inspecionar o JobDispatch do smoke.' }
$dispatch = $dispatchRaw | ConvertFrom-Json
if ($dispatch.execution_target -ne $ExpectedFallbackTarget -or -not $dispatch.route_decided_at) {
    throw "Fallback nao persistiu o destino esperado: $($dispatch.execution_target)."
}
if ([int]$dispatch.attempt_count -ne 1) { throw 'Smoke publicou o dispatch mais de uma vez.' }

if ($RequireWolTimeout -and $watch.Elapsed.TotalSeconds -lt [math]::Max(0, $wakeTimeout - 2)) {
    throw "Fallback ocorreu sem aguardar o timeout WoL configurado ($wakeTimeout s)."
}
$after = Invoke-ApiJson -Path 'auth/me' -Headers $headers
$debited = [int]$before.credits - [int]$after.credits
if ($debited -ne [int]$job.credit_cost -or $debited -ne [int]$dispatch.credit_cost) {
    throw 'Debito do smoke nao corresponde ao unico custo persistido.'
}

$finalStatus = [string]$dispatch.job_status
if ($SmallFixture) {
    $deadline = (Get-Date).AddSeconds($CompletionTimeoutSeconds)
    do {
        $current = Invoke-ApiJson -Path "jobs/$jobId" -Headers $headers
        $finalStatus = [string]$current.status
        if ($finalStatus -in @('completed', 'failed', 'cancelled')) { break }
        Start-Sleep -Seconds 5
    } while ((Get-Date) -lt $deadline)
    if ($finalStatus -ne 'completed') { throw "Render pequeno nao concluiu: $finalStatus" }
}

[ordered]@{
    status = 'passed'
    job_id = $jobId
    execution_target = [string]$dispatch.execution_target
    route_decided_at = [string]$dispatch.route_decided_at
    wol_wait_seconds = [math]::Round($watch.Elapsed.TotalSeconds, 2)
    debited_credits = $debited
    final_status = $finalStatus
    checked_at = (Get-Date).ToUniversalTime().ToString('o')
} | ConvertTo-Json -Depth 4
