from __future__ import annotations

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


def test_archive_uses_only_versioned_rclone_copy_to_crypt_remote_with_reserve_and_dry_run() -> None:
    source = script("archive-completed-jobs.ps1")

    assert "RCLONE_CRYPT_REMOTE" in source
    assert re.search(r'(?i)["\']copy["\']', source)
    assert not re.search(r"(?i)rclone(?:\.exe)?\s+sync\b", source)
    assert "150GB" in source
    assert "Get-PSDrive" in source
    assert "SupportsShouldProcess" in source
    assert "DryRun" in source and "--dry-run" in source
    assert 'Get-Date -Format "yyyy/MM/dd/HHmmss"' in source


def test_backup_produces_custom_postgres_and_consistent_sqlite_backups() -> None:
    source = script("backup-services.ps1")

    assert source.count("pg_dump") >= 2
    assert "--format=custom" in source or "-Fc" in source
    assert re.search(r"(?i)sqlite3(?:\.exe)?.*\.backup", source, re.DOTALL)
    assert not re.search(r"(?i)Copy-Item[^\n]*(status\.db|sqlite)", source)
    assert "RCLONE_CRYPT_REMOTE" in source
    assert re.search(r'(?i)["\']copy["\']', source)
    assert not re.search(r"(?i)rclone(?:\.exe)?\s+sync\b", source)


def test_backup_rotation_is_versioned_and_keeps_required_remote_and_local_counts() -> None:
    source = script("backup-services.ps1")

    assert "DailyRetention = 14" in source
    assert "WeeklyRetention = 8" in source
    assert "MonthlyRetention = 12" in source
    assert "LocalRetention = 3" in source
    assert all(bucket in source for bucket in ('"daily"', '"weekly"', '"monthly"'))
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
