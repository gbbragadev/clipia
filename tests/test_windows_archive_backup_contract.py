from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = (
    "archive-completed-jobs.ps1",
    "backup-services.ps1",
    "test-backup-restore.ps1",
)


def script(name: str) -> str:
    return (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")


def test_archive_uses_only_versioned_rclone_copy_to_crypt_remote_and_never_blocks_space_recovery() -> None:
    source = script("archive-completed-jobs.ps1")
    adapter_source = (REPO_ROOT / "app" / "services" / "job_archive.py").read_text(encoding="utf-8")

    assert "CLIPIA_RCLONE_CRYPT_REMOTE" in source
    assert '"copyto"' in adapter_source
    assert "cryptcheck" in adapter_source
    assert not re.search(r"(?i)rclone(?:\.exe)?\s+sync\b", source + adapter_source)
    assert "150GB" in source
    assert "Free-space reserve breached" not in source
    assert "Get-PSDrive" not in source
    assert "SupportsShouldProcess" in source
    assert "DryRun" in source and "WhatIfPreference" in source
    assert "scripts.archive_completed_jobs" in source


def test_archive_resolves_deployed_revision_before_git_checkout_metadata() -> None:
    source = script("archive-completed-jobs.ps1")

    deploy_marker = source.index('Join-Path $root "DEPLOY_REVISION"')
    app_git_sha = source.index("$env:APP_GIT_SHA")
    settings_git_sha = source.index("$env:GIT_SHA")
    git_fallback = source.index("Get-Command git")

    assert deploy_marker < app_git_sha < git_fallback
    assert deploy_marker < settings_git_sha < git_fallback


def test_backup_produces_custom_postgres_and_consistent_sqlite_backups() -> None:
    source = script("backup-services.ps1")

    assert source.count("pg_dump") >= 2
    assert "--format=custom" in source or "-Fc" in source
    assert re.search(r"(?i)sqlite3(?:\.exe)?.*\.backup", source, re.DOTALL)
    assert not re.search(r"(?i)Copy-Item[^\n]*(status\.db|sqlite)", source)
    assert "CLIPIA_RCLONE_CRYPT_REMOTE" in source
    assert "RCLONE_EXE" in source
    assert "Start-Process -FilePath $script:rcloneExe" in source
    assert "RedirectStandardOutput" in source and "RedirectStandardError" in source
    assert re.search(r'(?i)["\']copy["\']', source)
    assert not re.search(r"(?i)rclone(?:\.exe)?\s+sync\b", source)


def test_backup_rotation_is_versioned_and_keeps_required_remote_and_local_counts() -> None:
    source = script("backup-services.ps1")

    assert "DailyRetention = 14" in source
    assert "WeeklyRetention = 8" in source
    assert "MonthlyRetention = 12" in source
    assert "LocalRetention = 3" in source
    assert all(bucket in source for bucket in ("/daily", "/weekly", "/monthly"))
    assert "--dirs-only" in source
    assert "SupportsShouldProcess" in source
    assert "Remove-Item" in source
    assert "$PSCmdlet.ShouldProcess" in source


def test_backup_includes_reproducible_configuration_and_restore_scripts_without_secret_values() -> None:
    source = script("backup-services.ps1")

    assert "docker-compose.yml" in source
    assert "alembic.ini" in source
    assert "test-backup-restore.ps1" in source
    assert "archive-completed-jobs.ps1" in source
    assert not re.search(r"(?i)(password|token|secret)\s*=\s*[\"\'][^\"\'$]+[\"\']", source)


def test_archive_uses_configured_rclone_executable() -> None:
    source = (REPO_ROOT / "scripts" / "archive_completed_jobs.py").read_text(encoding="utf-8")

    assert 'os.environ.get("RCLONE_EXE", "rclone")' in source


def test_application_remote_name_cannot_override_the_rclone_crypt_backend() -> None:
    operational_sources = "\n".join(
        (
            script("archive-completed-jobs.ps1"),
            script("backup-services.ps1"),
            (REPO_ROOT / "scripts" / "archive_completed_jobs.py").read_text(encoding="utf-8"),
            (REPO_ROOT / "scripts" / "notebook" / "run-service-task.ps1").read_text(encoding="utf-8"),
            (REPO_ROOT / "scripts" / "notebook" / "always-on.config.example.psd1").read_text(encoding="utf-8"),
        )
    )

    assert "CLIPIA_RCLONE_CRYPT_REMOTE" in operational_sources
    assert "RCLONE_CRYPT_REMOTE" not in operational_sources.replace("CLIPIA_RCLONE_CRYPT_REMOTE", "")


def test_restore_uses_unique_isolated_destinations_and_emits_machine_readable_result() -> None:
    source = script("test-backup-restore.ps1")

    assert "[guid]::NewGuid()" in source
    assert "pg_restore" in source
    assert "createdb" in source
    assert "dropdb" in source
    assert "sqlite3" in source and ".restore" in source
    assert "Copy-Item" in source
    assert "ConvertTo-Json" in source
    assert "result.json" in source
    assert "Test-Path -LiteralPath $DestinationRoot" in source
    assert "destination already exists" in source.lower()
    assert not re.search(r"(?i)(clipia|traco)[-_ ]?(prod|production)", source)


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell parser unavailable")
@pytest.mark.parametrize("script_name", SCRIPTS)
def test_archive_and_backup_scripts_parse(script_name: str) -> None:
    path = REPO_ROOT / "scripts" / script_name
    command = (
        "$errors=$null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{path}', [ref]$null, [ref]$errors) > $null; "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_ }; exit 1 }"
    )
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def test_scripts_do_not_embed_cloud_credentials_or_crypt_passwords() -> None:
    combined = "\n".join(script(name) for name in SCRIPTS)
    forbidden_assignments = (
        r"(?i)RCLONE_CONFIG_PASS\s*=\s*[\"\'][^\"\']+[\"\']",
        r"(?i)(drive|google)[-_]?(token|client_secret)\s*=\s*[\"\'][^\"\']+[\"\']",
        r"(?i)(password|secret)\s*=\s*[\"\'][^\"\'$]+[\"\']",
    )

    for pattern in forbidden_assignments:
        assert re.search(pattern, combined) is None


def test_parameter_defaults_do_not_read_psscriptroot_before_script_execution() -> None:
    for script_name in SCRIPTS:
        source = script(script_name)
        parameter_block = source[: source.index("$ErrorActionPreference")]
        assert "$PSScriptRoot" not in parameter_block


def test_archive_entrypoint_invokes_real_database_lifecycle_and_crypt_verification() -> None:
    source = script("archive-completed-jobs.ps1")
    python_wrapper = REPO_ROOT / "scripts" / "archive_completed_jobs.py"

    assert "-m" in source and "scripts.archive_completed_jobs" in source
    assert python_wrapper.exists()
    wrapper_source = python_wrapper.read_text(encoding="utf-8")
    assert "SqlAlchemyJobArchiveRepository" in wrapper_source
    assert "RootedArchiveFileSystem" in wrapper_source
    assert "RcloneCryptUploader" in wrapper_source
    assert "purge_eligible" in wrapper_source
    assert "completed" in wrapper_source and "editable" in wrapper_source
    assert "cryptcheck" in (source + wrapper_source)


def test_archive_entrypoint_honors_explicit_or_environment_storage_root() -> None:
    source = script("archive-completed-jobs.ps1")
    wrapper_source = (REPO_ROOT / "scripts" / "archive_completed_jobs.py").read_text(encoding="utf-8")

    assert "[string]$StorageRoot" in source
    assert "$env:STORAGE_DIR" in source
    assert '"--storage-root"' in source
    assert '"--storage-root"' in wrapper_source
    assert "Path(settings.STORAGE_DIR)" in wrapper_source


def test_recursive_local_rotation_is_contained_versioned_and_same_version_verified() -> None:
    source = script("backup-services.ps1")
    remove_index = source.index("Remove-Item")

    assert "[System.IO.Path]::GetFullPath" in source
    assert "^\\d{8}T\\d{6}Z$" in source
    assert ".offsite-verified.json" in source
    assert "marker.version" in source
    assert "marker.remote_path" in source
    assert source.index("[System.IO.Path]::GetFullPath") < remove_index
    assert source.index("marker.version") < remove_index
    assert source.index("marker.remote_path") < remove_index


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell unavailable")
def test_backup_refuses_filesystem_root_before_any_external_command(tmp_path: Path) -> None:
    status_database = tmp_path / "status.db"
    status_database.write_bytes(b"fixture")
    environment = os.environ.copy()
    environment.update(
        {
            "CLIPIA_RCLONE_CRYPT_REMOTE": "archive-crypt:",
            "CLIPIA_DATABASE_URL": "postgresql://invalid/clipia",
            "TRACO_DATABASE_URL": "postgresql://invalid/traco",
        }
    )
    drive_root = Path(tmp_path.anchor)

    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-File",
            str(REPO_ROOT / "scripts" / "backup-services.ps1"),
            "-BackupRoot",
            str(drive_root),
            "-StatusDatabasePath",
            str(status_database),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 1
    assert "BackupRoot cannot be a filesystem root" in completed.stderr


def test_backup_verifies_same_version_and_backfills_weekly_and_monthly_buckets() -> None:
    source = script("backup-services.ps1")

    assert "cryptcheck" in source
    assert (
        'Invoke-Rclone "cryptcheck" $versionDirectory $dailyDestination "--one-way" '
        '"--include" "/.offsite-verified.json"'
    ) in source
    assert 'Invoke-Rclone "cryptcheck" $markerPath' not in source
    assert "Get-WeekPeriod" in source
    assert "Get-MonthPeriod" in source
    assert "Ensure-PeriodBackup" in source
    assert "Test-RemotePeriodMarker" in source
    assert ".period-verified.json" in source
    assert ".DayOfWeek -eq" not in source
    assert ".Day -eq 1" not in source


def test_remote_rotation_counts_only_versions_with_matching_verified_markers() -> None:
    source = script("backup-services.ps1")
    rotation = source[source.index("function Remove-OldRemoteVersions") : source.index("$resolvedBackupRoot")]

    assert "Test-RemoteDailyMarker" in rotation
    assert "Test-RemotePeriodMarker" in rotation
    assert rotation.index("Test-Remote") < rotation.index("Select-Object -Skip $Keep")
    assert '-MarkerKind "daily"' in source
    assert '-MarkerKind "weekly"' in source
    assert '-MarkerKind "monthly"' in source


def test_backup_always_contains_a_concrete_restorable_sample_project() -> None:
    source = script("backup-services.ps1")
    fixture = REPO_ROOT / "scripts" / "fixtures" / "restore-sample-project"

    assert fixture.is_dir()
    assert any(path.is_file() for path in fixture.rglob("*"))
    assert "fixtures\\restore-sample-project" in source
    assert "Sample project source does not exist" in source
    assert "Sample project source is empty" in source
    assert "sample-project" in source and "Copy-Item" in source


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell unavailable")
def test_weekly_backup_bucket_uses_iso_week_year_at_calendar_boundaries() -> None:
    path = REPO_ROOT / "scripts" / "backup-services.ps1"
    escaped_path = str(path).replace("'", "''")
    command = (
        "$ErrorActionPreference='Stop'; $tokens=$null; $errors=$null; "
        f"$ast=[System.Management.Automation.Language.Parser]::ParseFile('{escaped_path}',[ref]$tokens,[ref]$errors); "
        "$names=@('Get-IsoWeekYear','Get-WeekPeriod'); foreach($name in $names){ "
        "$node=$ast.Find({param($item) $item -is [System.Management.Automation.Language.FunctionDefinitionAst] "
        '-and $item.Name -eq $name},$true); if($null -eq $node){throw "missing $name"}; '
        "Invoke-Expression $node.Extent.Text }; "
        "Get-WeekPeriod -Date ([datetime]'2021-01-01'); Get-WeekPeriod -Date ([datetime]'2018-12-31')"
    )
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.splitlines() == ["2020-W53", "2019-W01"]


def test_restore_requires_exact_sqlite_quick_check_ok() -> None:
    source = script("test-backup-restore.ps1")

    assert "$quickCheckOutput" in source
    assert '"ok"' in source
    assert "quick_check returned" in source


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell unavailable")
@pytest.mark.parametrize("script_name", ["archive-completed-jobs.ps1", "backup-services.ps1"])
def test_operational_entrypoints_accept_documented_defaults_in_whatif(script_name: str, tmp_path: Path) -> None:
    environment = os.environ.copy()
    for variable in ("CLIPIA_RCLONE_CRYPT_REMOTE", "CLIPIA_DATABASE_URL", "TRACO_DATABASE_URL"):
        environment.pop(variable, None)
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-File",
            str(REPO_ROOT / "scripts" / script_name),
            "-WhatIf",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell unavailable")
def test_restore_writes_json_in_whatif_without_database_environment(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup"
    backup_path.mkdir()
    result_path = tmp_path / "restore-result.json"
    environment = os.environ.copy()
    environment.pop("RESTORE_POSTGRES_ADMIN_URL", None)

    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-File",
            str(REPO_ROOT / "scripts" / "test-backup-restore.ps1"),
            "-BackupPath",
            str(backup_path),
            "-ResultPath",
            str(result_path),
            "-WhatIf",
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert result_path.exists()
    assert json.loads(result_path.read_text(encoding="utf-8-sig"))["status"] == "what-if"


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell unavailable")
def test_restore_writes_failed_json_when_database_environment_is_missing(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup"
    backup_path.mkdir()
    result_path = tmp_path / "restore-result.json"
    environment = os.environ.copy()
    environment.pop("RESTORE_POSTGRES_ADMIN_URL", None)

    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-File",
            str(REPO_ROOT / "scripts" / "test-backup-restore.ps1"),
            "-BackupPath",
            str(backup_path),
            "-ResultPath",
            str(result_path),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 1
    result = json.loads(result_path.read_text(encoding="utf-8-sig"))
    assert result["status"] == "failed"
    assert "RESTORE_POSTGRES_ADMIN_URL" in result["error"]


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell unavailable")
def test_restore_rejects_non_ok_quick_check_even_when_sqlite_exits_zero(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup"
    backup_path.mkdir()
    for filename in ("clipia.dump", "traco.dump", "status-page.sqlite"):
        (backup_path / filename).write_bytes(b"fixture")
    (backup_path / "sample-project").mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for command in ("createdb", "pg_restore", "dropdb"):
        (fake_bin / f"{command}.cmd").write_text("@exit /b 0\n", encoding="ascii")
    (fake_bin / "sqlite3.cmd").write_text(
        "@echo off\n"
        'echo %* | findstr /C:"PRAGMA quick_check" >nul\n'
        "if %errorlevel%==0 (echo database disk image is malformed& exit /b 0)\n"
        "type nul > %1\n"
        "exit /b 0\n",
        encoding="ascii",
    )
    result_path = tmp_path / "restore-result.json"
    destination = tmp_path / "isolated"
    environment = os.environ.copy()
    environment["RESTORE_POSTGRES_ADMIN_URL"] = "postgresql://localhost/postgres"
    environment["PATH"] = f"{fake_bin}{os.pathsep}{environment['PATH']}"

    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-File",
            str(REPO_ROOT / "scripts" / "test-backup-restore.ps1"),
            "-BackupPath",
            str(backup_path),
            "-DestinationRoot",
            str(destination),
            "-ResultPath",
            str(result_path),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 1
    result = json.loads(result_path.read_text(encoding="utf-8-sig"))
    assert result["status"] == "failed"
    assert "quick_check returned" in result["error"]
    assert result["checks"]["status_database"] == "pending"
