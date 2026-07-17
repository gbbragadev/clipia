import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "scripts" / "notebook"


def source(name: str) -> str:
    return (NOTEBOOK / name).read_text(encoding="utf-8")


def test_startup_tasks_keep_core_services_running_on_battery() -> None:
    installer = source("install-startup-tasks.ps1")

    assert "-AllowStartIfOnBatteries" in installer
    assert "-DontStopIfGoingOnBatteries" in installer
    assert '"$TaskPrefix-RecoverData"' in installer
    assert "-User $principalName -Password $servicePassword" in installer
    assert '"$TaskPrefix-Clipia-Health"' in installer
    assert "-UserId 'SYSTEM'" in installer
    assert "'Clipia-Beat' = 'Clipia-Beat'" in installer


def test_service_code_is_read_only_for_the_background_account() -> None:
    installer = source("install-startup-tasks.ps1")

    assert "$servicesRoot = Split-Path -Parent $clipiaRoot" in installer
    assert "Assert-PathWithin -Path $codeRoot -Root $servicesRoot" in installer
    assert "Set-PrivateDirectoryTreeAcl -Path $servicesRoot" in installer
    assert "-ServiceRights 'RX'" in installer
    assert "Join-Path $clipiaRoot 'frontend\\.next\\cache'" in installer
    assert "Set-PrivateDirectoryTreeAcl -Path $frontendCache" in installer
    assert "-ServiceRights 'M'" in installer


def test_traco_mutable_state_defaults_live_outside_the_release() -> None:
    launcher = source("run-service-task.ps1")
    traco_block = launcher.split("'Traco-Stack' {", 1)[1].split("'StatusPage' {", 1)[0]

    assert "Join-Path $runtimeDataRoot 'traco'" in traco_block
    assert "TU_WAITLIST_DIR" in traco_block
    assert "TU_FEEDBACK_DIR" in traco_block
    assert "TU_EVENTS_DIR" in traco_block
    assert "TU_EVENTS_PATH" in traco_block
    assert "Join-Path $tracoRoot" not in traco_block.split("$tracoStateDefaults", 1)[1].split("$dockerEnv", 1)[0]


def test_service_launcher_guards_every_interrupted_release_with_the_generic_lease() -> None:
    launcher = source("run-service-task.ps1")

    assert '"$clipiaRoot.codex-previous"' in launcher
    assert "$TaskName -in $clipiaRuntimeTasks" in launcher
    assert "Test-Path -LiteralPath $interruptedReleaseLink" in launcher
    assert '"$($guard.Root).codex-previous"' in launcher
    assert "'StatusPage'" in launcher and "Scope = 'StatusPage'" in launcher
    assert "'Traco-Stack'" in launcher and "Scope = 'Traco'" in launcher
    assert ".always-on-release-transaction.json" in launcher
    assert "process_started_at_utc" in launcher
    assert "created_at_utc" in launcher
    assert "$leaseAge -gt 30" in launcher and "$fileAge -gt 30" in launcher
    assert "Get-Process -Id $leasePid" in launcher
    assert "ExpectedScope" in launcher


def _ps_single_quoted(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _write_service_launcher_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    services = tmp_path / "services"
    clipia = services / "clipia"
    traco = services / "traco-urbano"
    status = services / "status-page"
    for root in (clipia, traco, status):
        root.mkdir(parents=True, exist_ok=True)
    scripts = clipia / "scripts"
    scripts.mkdir()
    marker = tmp_path / "backend-started.txt"
    (scripts / "_run-backend.ps1").write_text(
        f"param([string]$Root)\nSet-Content -LiteralPath {_ps_single_quoted(marker)} -Value started\n",
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    secrets = tmp_path / "private.psd1"
    secrets.write_text(
        "@{\n"
        f"  ClipiaRoot = {_ps_single_quoted(clipia)}\n"
        f"  TracoRoot = {_ps_single_quoted(traco)}\n"
        f"  StatusPageRoot = {_ps_single_quoted(status)}\n"
        f"  RuntimeDataRoot = {_ps_single_quoted(runtime)}\n"
        "  DistroName = 'TestDistro'\n"
        "  Environment = @{\n"
        "    JWT_SECRET = '0123456789abcdef0123456789abcdef'\n"
        "    CORS_ORIGINS = 'https://clipia.invalid'\n"
        "    METRICS_TOKEN = '0123456789abcdef'\n"
        "    FRONTEND_URL = 'https://clipia.invalid'\n"
        "    BACKEND_URL = 'https://api.clipia.invalid'\n"
        "    TRUSTED_HOSTS = 'clipia.invalid'\n"
        "  }\n"
        "  TaskEnvironment = @{}\n"
        "}\n",
        encoding="utf-8",
    )
    (services / "clipia.codex-previous").mkdir()
    return secrets, marker, services


def _run_service_launcher(secrets: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(NOTEBOOK / "run-service-task.ps1"),
            "-TaskName",
            "Clipia-API",
            "-SecretsPath",
            str(secrets),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_service_launcher_allows_only_a_fresh_matching_live_release_lease(tmp_path: Path) -> None:
    secrets, marker, services = _write_service_launcher_fixture(tmp_path)
    rejected = _run_service_launcher(secrets)
    assert rejected.returncode != 0
    assert "sem lease de transacao" in (rejected.stdout + rejected.stderr)

    process_started = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"(Get-Process -Id {os.getpid()}).StartTime.ToUniversalTime().ToString('o')",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout.strip()
    lease_path = services / ".always-on-release-transaction.json"
    lease = {
        "schema_version": 1,
        "transaction_id": "00000000-0000-0000-0000-000000000001",
        "scope": "Clipia",
        "pid": os.getpid(),
        "process_started_at_utc": process_started,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    lease_path.write_text(json.dumps(lease), encoding="utf-8")
    accepted = _run_service_launcher(secrets)
    assert accepted.returncode == 0, accepted.stderr
    assert marker.read_text(encoding="utf-8").strip() == "started"

    marker.unlink()
    lease["scope"] = "StatusPage"
    lease_path.write_text(json.dumps(lease), encoding="utf-8")
    wrong_scope = _run_service_launcher(secrets)
    assert wrong_scope.returncode != 0
    assert "nao pertence ao escopo Clipia" in (wrong_scope.stdout + wrong_scope.stderr)
    assert not marker.exists()

    lease["scope"] = "Clipia"
    lease["created_at_utc"] = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
    lease_path.write_text(json.dumps(lease), encoding="utf-8")
    stale = _run_service_launcher(secrets)
    assert stale.returncode != 0
    assert "expirado" in (stale.stdout + stale.stderr)
    assert not marker.exists()


def test_task_classes_have_distinct_restart_policies() -> None:
    installer = source("install-startup-tasks.ps1")
    service_settings = installer.split("$serviceSettings =", 1)[1].split("$maintenanceSettings =", 1)[0]
    maintenance_settings = installer.split("$maintenanceSettings =", 1)[1].split("$recoverySettings =", 1)[0]
    recovery_settings = installer.split("$recoverySettings =", 1)[1].split("$principal =", 1)[0]

    assert "-RestartCount 99" in service_settings
    assert "RestartCount" not in maintenance_settings
    assert "RestartInterval" not in maintenance_settings
    assert "-MultipleInstances IgnoreNew" in maintenance_settings
    assert "RestartCount" not in recovery_settings
    assert "RestartInterval" not in recovery_settings
    assert "-MultipleInstances IgnoreNew" in recovery_settings


def test_operational_scripts_are_immutable_and_state_is_separate() -> None:
    installer = source("install-startup-tasks.ps1")

    assert "Join-Path $runtimeRoot 'ops-bin'" in installer
    assert "Join-Path $runtimeRoot 'ops-state'" in installer
    assert "Set-PrivateDirectoryTreeAcl -Path $opsBinRoot" in installer
    assert "-ServiceRights 'RX'" in installer
    assert "Set-PrivateDirectoryTreeAcl -Path $opsStateRoot" in installer
    assert "-ServiceRights 'M'" in installer
    assert '-ClipiaRoot "{2}" -StateRoot "{3}" -LogPath "{4}"' in installer


def test_release_entrypoints_are_copied_outside_the_active_junction() -> None:
    installer = source("install-startup-tasks.ps1")

    assert "Join-Path $runtimeDataRoot 'ops\\release'" in installer
    assert "Assert-PathWithin -Path $releaseOpsRoot -Root $runtimeDataRoot" in installer
    for name in (
        "release-common.ps1",
        "prepare-release.ps1",
        "publish-release.ps1",
        "rollback-release.ps1",
        "secondary-release-common.ps1",
        "seal-secondary-release.ps1",
        "publish-secondary-release.ps1",
        "rollback-secondary-release.ps1",
    ):
        assert f"'{name}'" in installer
    assert "[IO.FileAttributes]::ReparsePoint" in installer
    assert "Get-FileHash -LiteralPath $destinationPath -Algorithm SHA256" in installer
    assert "Join-Path $releaseOpsRoot 'manifest.json'" in installer
    assert "Set-PrivateDirectoryTreeAcl -Path $releaseOpsRoot" in installer
    assert "-ServiceRights 'RX'" in installer


def test_watchdog_separates_liveness_from_dependency_recovery() -> None:
    watchdog = source("health-watchdog.ps1")

    assert "http://127.0.0.1:8005/health'" in watchdog
    assert "http://127.0.0.1:8005/health/deep'" in watchdog
    assert 'Start-ScheduledTask -TaskName "$TaskPrefix-RecoverData"' in watchdog
    assert "deep.checks.database.status" in watchdog
    assert "deep.checks.redis.status" in watchdog
    assert "Stop-ListeningProcess $backendSpec" in watchdog
    assert "Restart-ScheduledTask" not in watchdog
    assert 'Start-ServiceTaskForMissingListener "$TaskPrefix-Clipia-API"' in watchdog
    assert 'Start-ServiceTaskForMissingListener "$TaskPrefix-Clipia-Frontend"' in watchdog


def test_watchdog_trusts_and_terminates_only_owned_primary_listeners() -> None:
    watchdog = source("health-watchdog.ps1")

    for port in ("8005", "3003", "8090"):
        assert f"Port = {port}" in watchdog
    assert "[string]$ClipiaRoot = 'C:\\Services\\clipia'" in watchdog
    assert "CommandPattern" in watchdog
    assert "Get-CimInstance Win32_Process" in watchdog
    assert "ParentProcessId" in watchdog
    assert "Test-ProcessTreeCommandPattern" in watchdog
    assert "processo inesperado; watchdog nao vai confiar nem encerrar" in watchdog
    assert watchdog.index("Get-OwnedListenerProcessIds -Spec $Spec") < watchdog.index("Stop-Process -Id $owner")
    assert "return [int]$response.StatusCode -eq 200" in watchdog
    assert "Exception.Response" not in watchdog
    assert "incluindo 404" in watchdog
    assert "else { Set-Counter 'backend' 0 }" not in watchdog
    assert "else { Set-Counter 'frontend' 0 }" not in watchdog


def test_watchdog_marks_cooldown_only_after_scheduler_accepts_recovery() -> None:
    watchdog = source("health-watchdog.ps1")
    recovery_block = watchdog.split('Write-WatchdogLog "Acionando $TaskPrefix-RecoverData', 1)[1]

    start = recovery_block.index('Start-ScheduledTask -TaskName "$TaskPrefix-RecoverData" -ErrorAction Stop')
    accepted = recovery_block.index("$acceptedTask.State -ne 'Running'")
    stamp = recovery_block.index("Set-Content -LiteralPath $stampPath")
    assert start < accepted < stamp
    assert "cooldown nao marcado" in recovery_block
    assert "last-data-recovery-attempt.txt" in watchdog
    assert "last-data-recovery-success.txt" in watchdog


def test_recovery_restarts_only_the_configured_distro_then_validates_protocols_and_deep_health() -> None:
    recovery = source("recover-data-services.ps1")

    assert "& wsl.exe --terminate $DistroName" in recovery
    assert "wsl.exe --shutdown" not in recovery
    assert "Start-Sleep -Seconds 8" in recovery
    assert "Start-ScheduledTask -TaskName $dataTask" in recovery
    assert "Test-PortListening 5435" in recovery
    assert "Test-PortListening 6382" in recovery
    assert "pg_isready -q" in recovery
    assert 'GetBytes("*1`r`n`$4`r`nPING`r`n")' in recovery
    assert "StartsWith('+PONG')" in recovery
    assert "http://127.0.0.1:8005/health/deep" in recovery
    assert "$deep.status -eq 'healthy'" in recovery
    assert "$deep.checks.database.status -eq 'up'" in recovery
    assert "$deep.checks.redis.status -eq 'up'" in recovery
    assert "ServiceAccountPassword" not in recovery


def test_recovery_has_attempt_guard_and_records_success_only_after_full_validation() -> None:
    recovery = source("recover-data-services.ps1")

    assert "last-data-recovery-attempt.txt" in recovery
    assert "last-data-recovery-success.txt" in recovery
    assert "MinAttemptIntervalMinutes" in recovery
    assert "Write-RecoveryEvent 'suppressed'" in recovery
    attempt = recovery.index("Set-Content -LiteralPath $attemptPath")
    terminate = recovery.index("& wsl.exe --terminate $DistroName")
    success = recovery.index("Set-Content -LiteralPath $successPath")
    deep_failure = recovery.index("if (-not $deepReady)")
    assert attempt < terminate
    assert deep_failure < success


def test_recovery_scripts_parse_without_execution() -> None:
    for name in ("health-watchdog.ps1", "recover-data-services.ps1", "install-startup-tasks.ps1"):
        path = NOTEBOOK / name
        command = (
            "$errors=$null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{path}',[ref]$null,[ref]$errors)>$null; "
            "if($errors.Count){$errors|ForEach-Object{Write-Error $_};exit 1}"
        )
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
