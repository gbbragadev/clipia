from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "scripts" / "notebook"


STATE_CHANGING = (
    "bootstrap-notebook.ps1",
    "install-startup-tasks.ps1",
    "configure-storage-share.ps1",
    "configure-cloudflare.ps1",
)


def read(name: str) -> str:
    return (NOTEBOOK / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", STATE_CHANGING)
def test_mutating_entrypoints_are_admin_whatif_and_secret_file_driven(name: str) -> None:
    source = read(name)
    assert "[CmdletBinding(SupportsShouldProcess = $true)]" in source
    assert "Test-Administrator" in source
    assert "$PSCmdlet.ShouldProcess" in source
    assert "Import-PowerShellDataFile" in source
    assert "Assert-SecretsOutsideRepository" in source


def test_bootstrap_is_per_user_noninteractive_and_ac_only() -> None:
    source = read("bootstrap-notebook.ps1")
    common = read("common.ps1")
    assert "memory=6GB" in source
    assert "processors=4" in source
    assert "wsl.exe --import" in source
    assert "Register-ScheduledTask" in source and "-LogonType Password" in source
    assert "Start-Process" not in source
    assert "bootstrap-runs" in source
    assert "[IO.File]::Move" in source
    assert "AlwaysOn-Bootstrap-*" in source
    assert "New-ScheduledTaskTrigger -Once" not in source
    assert "terminou sem resultado" in source
    assert "permaneceu registrada depois do cleanup" in source
    assert "systemd=true" in source
    assert "docker-ce" in source and "docker-compose-plugin" in source
    assert "standby-timeout-ac" in source
    assert "SUB_BUTTONS" in source and "LIDACTION" in source
    assert "standby-timeout-dc" not in source.lower()
    assert "setdcvalueindex" not in source.lower()
    assert not re.search(r"Set-ItemProperty[^\n]+AutoAdminLogon", source, re.IGNORECASE)
    assert "DefaultPassword" not in source
    assert "SERVICE_RUNTIME_DIR" in source
    assert "'RX'" in source and "(OI)(CI)($ServiceRights)" in common
    assert "'M'" in source and "(OI)(CI)($ServiceRights)" in common
    assert "*S-1-5-32-544:(OI)(CI)(F)" in common
    assert "Add-DenyInteractiveLogonRights" in source
    assert "Add-BatchLogonRight" in source
    assert "finally" in source
    assert "SeDenyInteractiveLogonRight" in common
    assert "SeDenyRemoteInteractiveLogonRight" in common
    assert "SeBatchLogonRight" in common
    assert "0x00000810" in common


def test_recursive_acl_grants_are_inherited_from_the_tree_root() -> None:
    common = read("common.ps1")
    bootstrap = read("bootstrap-notebook.ps1")

    assert "function Grant-DirectoryTreeAccess" in common
    assert "function Set-PrivateDirectoryTreeAcl" in common
    assert "Reset-DirectoryChildrenAcl" in common
    assert "Get-DirectoryAclResetPlan" in common
    assert "[IO.FileAttributes]::ReparsePoint" in common
    assert "'/Q'" in common
    assert "Grant-DirectoryTreeAccess -Path $repository" in bootstrap
    assert "Set-PrivateDirectoryTreeAcl -Path $path" in bootstrap
    assert "Set-PrivateDirectoryTreeAcl -Path $wslInstallRoot" in bootstrap
    assert not re.search(r"/grant:r[^\r\n]+\(OI\)\(CI\)[^\r\n]+/T\s+/C", bootstrap)
    grant_helper = common.split("function Grant-DirectoryTreeAccess", 1)[1].split(
        "function Set-PrivateDirectoryTreeAcl", 1
    )[0]
    private_helper = common.split("function Set-PrivateDirectoryTreeAcl", 1)[1].split("function Set-PrivateFileAcl", 1)[
        0
    ]
    assert "Reset-DirectoryChildrenAcl" not in grant_helper
    assert "Reset-DirectoryChildrenAcl" in private_helper


@pytest.mark.skipif(os.name != "nt", reason="ACL and junction behavior is Windows-specific")
def test_acl_reset_does_not_follow_reparse_points_or_fail_on_dangling_junctions(tmp_path: Path) -> None:
    common = NOTEBOOK / "common.ps1"
    script = tmp_path / "exercise-acl-reset.ps1"
    root = tmp_path / "services"
    physical = root / "release" / "nested"
    external = tmp_path / "external"
    dangling_target = tmp_path / "removed-target"
    script.write_text(
        f"""
$ErrorActionPreference = 'Stop'
. '{str(common).replace("'", "''")}'
$root = '{str(root).replace("'", "''")}'
$physical = '{str(physical).replace("'", "''")}'
$external = '{str(external).replace("'", "''")}'
$danglingTarget = '{str(dangling_target).replace("'", "''")}'
New-Item -ItemType Directory -Path $physical, $external, $danglingTarget -Force | Out-Null
$physicalFile = Join-Path $physical 'physical.txt'
$sentinel = Join-Path $external 'sentinel.txt'
Set-Content -LiteralPath $physicalFile -Value 'physical'
Set-Content -LiteralPath $sentinel -Value 'external'
& icacls.exe $physicalFile /inheritance:r /grant:r "${{env:USERNAME}}:(R)" /Q | Out-Null
if ($LASTEXITCODE -ne 0) {{ throw 'unable to prepare physical ACL' }}
& icacls.exe $sentinel /inheritance:r /grant:r "${{env:USERNAME}}:(R)" /Q | Out-Null
if ($LASTEXITCODE -ne 0) {{ throw 'unable to prepare sentinel ACL' }}
$sentinelBefore = (Get-Acl -LiteralPath $sentinel).Sddl
New-Item -ItemType Junction -Path (Join-Path $physical 'external-link') -Target $external | Out-Null
$danglingLink = Join-Path $physical 'dangling-link'
New-Item -ItemType Junction -Path $danglingLink -Target $danglingTarget | Out-Null
[IO.Directory]::Delete($danglingTarget)
Reset-DirectoryChildrenAcl -Path $root
$result = [ordered]@{{
    sentinel_unchanged = ((Get-Acl -LiteralPath $sentinel).Sddl -eq $sentinelBefore)
    physical_inherits = (-not (Get-Acl -LiteralPath $physicalFile).AreAccessRulesProtected)
    dangling_preserved = ([IO.Directory]::Exists($danglingLink) -or (Test-Path -LiteralPath $danglingLink))
}}
$result | ConvertTo-Json -Compress
""",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    assert result == {
        "sentinel_unchanged": True,
        "physical_inherits": True,
        "dangling_preserved": True,
    }


def test_docker_is_enabled_only_after_wsl_restarts_with_systemd() -> None:
    source = read("bootstrap-notebook.ps1")

    assert "systemctl enable docker" not in source
    assert "for attempt in $(seq 1 30)" in source
    assert "systemctl enable --now docker 2>&1" in source
    assert "systemctl is-enabled --quiet docker" in source
    assert "systemctl is-active --quiet docker" in source
    assert source.index("wsl.exe --terminate") < source.index("$activationEncoded | base64 -d | bash")


def test_startup_tasks_run_without_login_and_restart() -> None:
    source = read("install-startup-tasks.ps1")
    assert "New-ScheduledTaskTrigger -AtStartup" in source
    assert "MSFT_TaskEventTrigger" in source
    assert "Microsoft-Windows-Power-Troubleshooter" in source
    assert "EventID=1" in source
    assert "Delay = 'PT10S'" in source
    assert "-Triggers @($startup, $resume)" in source
    assert "-Triggers @($startup, $archiveDaily)" in source
    assert "-Triggers @($startup, $backupDaily)" in source
    assert "TASK_LOGON_PASSWORD" in source
    assert "RestartCount" in source and "RestartInterval" in source
    for task in (
        "Clipia-Control",
        "Clipia-Dispatch",
        "Clipia-Beat",
        "Clipia-RenderNotebook",
        "Traco-Stack",
        "StatusPage",
        "Ops-Companion",
    ):
        assert task in source


def test_startup_tasks_use_a_content_addressed_stable_service_launcher() -> None:
    installer = read("install-startup-tasks.ps1")

    assert "Join-Path $runtimeDataRoot 'ops\\service'" in installer
    assert "@('common.ps1', 'run-service-task.ps1', 'run-data-services.ps1')" in installer
    assert "Get-FileHash -LiteralPath $sourcePath -Algorithm SHA256" in installer
    assert 'Join-Path $serviceOpsRoot "v1-$bundleHash"' in installer
    assert "Join-Path $serviceVersionRoot 'manifest.json'" in installer
    assert "Set-PrivateDirectoryTreeAcl -Path $serviceOpsRoot" in installer
    assert "-ServiceRights 'RX'" in installer
    assert "Assert-PlainInstallerPath -Path $launcher" in installer
    assert "-WorkingDirectory $clipiaRoot" in installer
    assert "-WorkingDirectory $repositoryRoot" not in installer
    action_block = installer.split("function Register-AlwaysOnTask", 1)[1].split("$startupTasks", 1)[0]
    assert "$launcher" in action_block
    assert "$PSScriptRoot 'run-service-task.ps1'" not in action_block


def test_smb_is_media_only_with_tailscale_firewall_scope() -> None:
    source = read("configure-storage-share.ps1")
    assert "100.64.0.0/10" in source
    assert "LocalPort 445" in source
    assert "ClipiaMedia" in source
    assert "Assert-MediaPath" in source
    assert "RuntimeDataRoot" in source
    assert "ClipiaRoot" not in source
    assert "New-SmbShare" in source
    assert "-FullAccess $sharePrincipal" in source
    assert "-FullAccess 'Everyone'" not in source
    assert "0.0.0.0/0" not in source
    assert "$access.AccountName -ne $sharePrincipal" in source


def test_private_runtime_paths_are_explicit_and_outside_repositories() -> None:
    data_runner = read("run-data-services.ps1")
    service_runner = read("run-service-task.ps1")
    assert "StatusPageRoot" in data_runner
    assert "Assert-SecretsOutsideRepository -SecretsPath $dockerEnvPath" in data_runner
    assert "-BackupRoot $backupRoot" in service_runner
    assert "StatusDatabasePath" in service_runner
    assert "RestoreResultPath" in service_runner
    assert "-ResultPath $restoreResult" in service_runner
    assert "-PythonPath $python" in service_runner
    assert "TRACO_WEB_DATABASE_URL" in service_runner
    assert "TaskEnvironment" in service_runner
    assert "Set-ClipiaEnvironment" in service_runner
    assert "Set-ClipiaReleaseProvenance" in service_runner
    assert "DEPLOY_REVISION" in service_runner
    assert "$env:GIT_SHA = $revision" in service_runner
    assert "$env:DEPLOYED_AT = $createdAt" in service_runner
    assert "RESTORE_POSTGRES_ADMIN_URL" in service_runner
    assert "CLOUDFLARE_API_TOKEN" in service_runner
    assert "Set-ConfiguredEnvironment -All" not in service_runner
    assert "StatusPage.APP_PASSWORD" in service_runner
    assert "StatusPage.JWT_SECRET" in service_runner
    assert "StatusPage.WEB_ORIGIN" in service_runner
    assert "RcloneConfigPath" in read("bootstrap-notebook.ps1")
    assert "foreach ($entry in $config.Environment.GetEnumerator())" not in service_runner
    assert "-Mode StartRestore" in service_runner and "-Mode StopRestore" in service_runner
    for runner in (service_runner, data_runner):
        assert "-RepositoryRoots @($clipiaRoot, $tracoRoot, $statusRoot)" in runner
        assert "Join-Path $PSScriptRoot '..\\..'" not in runner

    for script in ("_run-backend.ps1", "_run-worker.ps1", "_run-frontend.ps1"):
        assert "SERVICE_RUNTIME_DIR" in (ROOT / "scripts" / script).read_text(encoding="utf-8")
    backend_launcher = (ROOT / "scripts" / "_run-backend.ps1").read_text(encoding="utf-8")
    assert "$ErrorActionPreference = 'Continue'" in backend_launcher
    assert "CLOUDFLARE_API_TOKEN" not in backend_launcher
    assert "CLOUDFLARE_API_TOKEN" not in (ROOT / "scripts" / "_run-worker.ps1").read_text(encoding="utf-8")

    template = read("always-on.config.example.psd1")
    for key in (
        "JWT_SECRET",
        "CORS_ORIGINS",
        "METRICS_TOKEN",
        "FRONTEND_URL",
        "BACKEND_URL",
        "TRUSTED_HOSTS",
        "TRACO_WEB_DATABASE_URL",
        "NEXT_PUBLIC_BASE_PATH",
        "NEXT_PUBLIC_ENGINE_URL",
        "NEXT_PUBLIC_MOCK",
        "CONTROL_HEARTBEAT_KEY",
        "DISPATCH_HEARTBEAT_KEY",
        "NOTEBOOK_HEARTBEAT_KEY",
        "LOCAL_WORKER_HEARTBEAT_TTL_SECONDS",
        "LOCAL_WORKER_HEARTBEAT_POLL_SECONDS",
        "RCLONE_CONFIG",
        "RCLONE_EXE",
    ):
        assert key in template
        if key.startswith("NEXT_PUBLIC_"):
            assert key in service_runner
    assert "scripts\\fixtures\\restore-sample-project" in template
    assert "127.0.0.1:5436/postgres" in template


def test_cloudflare_denies_kindle_before_status_catchall() -> None:
    source = read("configure-cloudflare.ps1")
    deny = source.index("path: ^/kindle(/.*)?$")
    status = source.index("service: http://127.0.0.1:8000")
    assert deny < status
    assert "http_status:404" in source
    assert source.count("path: ^/app(/.*)?$") == 2
    assert source.count("path: ^/app/api/health/deep$") == 2
    assert "path: ^/health/deep$" in source
    assert "ClipiaWww" in source and "TracoWww" in source
    for forbidden in (":5432", ":5435", ":6379", ":6382", ":8010", ":8090", ":445"):
        assert forbidden not in source


def test_data_services_are_loopback_only() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert compose.count("postgres:17-alpine") == 1
    assert "pgvector/pgvector:pg17" in compose
    assert '"127.0.0.1:5435:5432"' in compose
    assert '"127.0.0.1:6382:6379"' in compose
    assert '"5435:5432"' not in compose.replace('"127.0.0.1:5435:5432"', "")
    assert '"6382:6379"' not in compose.replace('"127.0.0.1:6382:6379"', "")


def test_storage_share_removes_other_non_special_shares() -> None:
    source = read("configure-storage-share.ps1")
    assert "$allowedShares = @($ShareName, 'ADMIN$', 'C$', 'IPC$')" in source
    assert "Get-SmbShare" in source
    assert "Remove-SmbShare -Name $share.Name -Force" in source


def test_data_task_keeps_wsl_alive_while_docker_is_healthy() -> None:
    source = read("run-data-services.ps1")

    assert "while systemctl is-active --quiet docker" in source
    assert "sleep 30" in source
    assert source.index("up -d db") < source.index("while systemctl is-active --quiet docker")
    assert "Keepalive do WSL encerrou inesperadamente" in source


def test_smoke_is_read_only_by_default_and_public_kindle_is_negative() -> None:
    source = read("smoke-always-on.ps1")
    assert "$config.ContainsKey('TaskPrefix')" in source
    assert "[string]$config['TaskPrefix']" in source
    assert "foreach ($httpAttempt in 1..2)" in source
    assert "Start-Sleep -Seconds 11" in source
    assert "[switch]$AllowRenderTest" in source
    assert "if ($AllowRenderTest)" in source
    assert "$PSCmdlet.ShouldProcess" in source
    assert "PublicStatusUrl" in source and "/kindle" in source
    assert "ExpectedStatus 404" in source
    assert "foreach ($kindleAttempt in 1..2)" in source
    assert "$forbidden = @(" in source
    assert "150GB" in source
    assert "desktop-heartbeat" in source and "ExpectedStatus 200" in source
    assert "ExpectedStatus 503" in source and "ExpectedBodyValue 'unhealthy'" in source
    assert "RequireWolTimeout" in source
    assert "LastRunTime -ge $lastBoot" in source
    fallback = read("render-fallback-smoke.ps1")
    assert "SecretsPath" in fallback
    assert "route_decided_at" in fallback
    assert "attempt_count" in fallback
    assert "RequireWolTimeout" in fallback
    assert "debited" in fallback


def test_scripts_do_not_contain_secret_values_or_public_database_routes() -> None:
    sources = "\n".join(path.read_text(encoding="utf-8") for path in NOTEBOOK.glob("*.ps1"))
    patterns = (
        r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
        r"ghp_[A-Za-z0-9]{20,}",
        r"sk-[A-Za-z0-9]{20,}",
        r"AIza[A-Za-z0-9_-]{30,}",
    )
    for pattern in patterns:
        assert not re.search(pattern, sources)


def test_qsv_benchmark_requires_speed_visual_audio_and_subtitle_parity() -> None:
    source = read("benchmark-qsv.ps1")
    for expected in ("libx264", "h264_qsv", "0.30", "SSIM", "audio", "subtitle"):
        assert expected in source
    assert "$speedGain -ge 0.30 -and $streamsMatch -and $visualMatch -and $audioMatch -and $subtitleMatch" in source
    assert "Get-DecodedAudioHash" in source
    assert "Get-NormalizedSubtitleHash" in source
    assert "Write-BenchmarkResult" in source
    ssim_function = source[source.index("function Get-Ssim") : source.index("function Get-StreamContract")]
    assert "$ErrorActionPreference = 'Continue'" in ssim_function
    assert "$ssimExitCode = $LASTEXITCODE" in ssim_function
    assert "finally { $ErrorActionPreference = $previousErrorActionPreference }" in ssim_function
