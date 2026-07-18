from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "scripts" / "notebook"


def read(name: str) -> str:
    return (NOTEBOOK / name).read_text(encoding="utf-8")


def ps_literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def run_powershell(command: str, *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def make_candidate(tmp_path: Path, *, published: bool = False) -> tuple[Path, Path, str]:
    releases = tmp_path / "services" / "releases"
    candidate = releases / "clipia-test"
    revision = "abcdef0123456789"
    files = {
        "SOURCE_REVISION": revision,
        "DEPLOY_REVISION": revision,
        ".venv312/Scripts/python.exe": "runtime",
        "frontend/.next/BUILD_ID": "build-id",
        "frontend/.next/standalone/server.js": "server",
        "app/main.py": "print('ok')\n",
    }
    for relative, content in files.items():
        target = candidate / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    content_files = sorted(path for path in candidate.rglob("*") if path.is_file())
    manifest = {
        "schema_version": 1,
        "revision": revision,
        "database_rollback_mode": "forward-compatible",
        "created_at": "2026-07-17T12:00:00Z",
        "critical_files": [
            {
                "path": str(path.relative_to(candidate)).replace("/", "\\"),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in content_files
        ],
    }
    (candidate / "RELEASE-MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    if published:
        (candidate / "PUBLISHED.json").write_text(
            json.dumps({"revision": revision, "published_at": "2026-07-17T12:01:00Z"}),
            encoding="utf-8",
        )
    return releases, candidate, revision


@pytest.mark.skipif(os.name != "nt", reason="junction behavior is Windows-specific")
def test_restore_previous_junction_is_noninteractive_and_preserves_both_targets(tmp_path: Path) -> None:
    common = NOTEBOOK / "release-common.ps1"
    services = tmp_path / "services"
    current_target = services / "releases" / "clipia-current"
    previous_target = services / "releases" / "clipia-previous"
    active = services / "clipia"
    previous = services / "clipia.codex-previous"
    current_target.mkdir(parents=True)
    previous_target.mkdir(parents=True)
    (current_target / "current-sentinel.txt").write_text("current", encoding="utf-8")
    (previous_target / "previous-sentinel.txt").write_text("previous", encoding="utf-8")

    command = f"""
$ErrorActionPreference = 'Stop'
. {ps_literal(common)}
New-Item -ItemType Junction -Path {ps_literal(active)} -Target {ps_literal(current_target)} | Out-Null
New-Item -ItemType Junction -Path {ps_literal(previous)} -Target {ps_literal(previous_target)} | Out-Null
$restored = Restore-PreviousServiceJunction -ActivePath {ps_literal(active)}
[ordered]@{{
    restored = $restored
    active_target = Get-JunctionTarget {ps_literal(active)}
    previous_exists = Test-Path -LiteralPath {ps_literal(previous)}
}} | ConvertTo-Json -Compress
"""
    completed = run_powershell(command)

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload == {
        "restored": True,
        "active_target": str(previous_target),
        "previous_exists": False,
    }
    assert (current_target / "current-sentinel.txt").read_text(encoding="utf-8") == "current"
    assert (previous_target / "previous-sentinel.txt").read_text(encoding="utf-8") == "previous"


def test_release_candidate_is_reproducible_locked_and_recursively_secret_free() -> None:
    prepare = read("prepare-release.ps1")
    common = read("release-common.ps1")

    assert "Expand-Archive" in prepare
    assert "DEPLOY_REVISION" in prepare
    assert "RELEASE-MANIFEST.json" in prepare
    assert "Get-FileHash" in prepare
    assert "requirements-runtime.lock" in prepare
    assert "--no-deps -e $candidate" in prepare
    assert "npm.cmd ci" in prepare
    assert "npm.cmd run build" in prepare
    assert prepare.index("Assert-NoReleaseSecrets") < prepare.index("-m venv")
    assert "Get-ChildItem -LiteralPath $directory -Force" in common
    assert "'.env.example', '.env.sample'" in common
    assert "cookies*.json" in common
    assert "Assert-NoReparsePoints" in common


def test_candidate_validation_detects_hash_tampering_and_nested_secret(tmp_path: Path) -> None:
    releases, candidate, revision = make_candidate(tmp_path)
    common = NOTEBOOK / "release-common.ps1"
    base = (
        f". {ps_literal(common)}; "
        f"$result=Assert-ReleaseCandidate -CandidateRoot {ps_literal(candidate)} "
        f"-ReleasesRoot {ps_literal(releases)}; "
        f"if($result.Revision -ne '{revision}'){{exit 9}}"
    )
    valid = run_powershell(base)
    assert valid.returncode == 0, valid.stderr

    (candidate / "app" / "main.py").write_text("tampered", encoding="utf-8")
    tampered = run_powershell(base)
    assert tampered.returncode != 0
    assert "hash verification failed" in (tampered.stderr + tampered.stdout)

    releases, candidate, _ = make_candidate(tmp_path / "coverage-case")
    (candidate / "app" / "unmanifested.py").write_text("print('hidden')", encoding="utf-8")
    uncovered = run_powershell(
        f". {ps_literal(common)}; Assert-ReleaseCandidate -CandidateRoot {ps_literal(candidate)} "
        f"-ReleasesRoot {ps_literal(releases)}"
    )
    assert uncovered.returncode != 0
    assert "complete candidate tree" in (uncovered.stderr + uncovered.stdout)

    releases, candidate, _ = make_candidate(tmp_path / "secret-case")
    nested_secret = candidate / "nested" / "private" / ".env.production"
    nested_secret.parent.mkdir(parents=True)
    nested_secret.write_text("TOKEN=fake", encoding="utf-8")
    secret_check = run_powershell(
        f". {ps_literal(common)}; Assert-ReleaseCandidate -CandidateRoot {ps_literal(candidate)} "
        f"-ReleasesRoot {ps_literal(releases)}"
    )
    assert secret_check.returncode != 0
    assert "forbidden private runtime state" in (secret_check.stderr + secret_check.stdout)


def test_secret_scan_allows_public_ca_bundle_but_rejects_private_pem(tmp_path: Path) -> None:
    common = NOTEBOOK / "release-common.ps1"
    root = tmp_path / "candidate"
    certifi = root / ".venv" / "Lib" / "site-packages" / "certifi"
    certifi.mkdir(parents=True)
    (certifi / "cacert.pem").write_text(
        "-----BEGIN CERTIFICATE-----\nZmFrZS1wdWJsaWMtY2E=\n-----END CERTIFICATE-----\n",
        encoding="ascii",
    )

    public_ca = run_powershell(f". {ps_literal(common)}; Assert-NoReleaseSecrets -Root {ps_literal(root)}")
    assert public_ca.returncode == 0, public_ca.stderr

    (root / "nested-private.pem").write_text(
        "-----BEGIN PRIVATE KEY-----\nZmFrZS1wcml2YXRlLWtleQ==\n-----END PRIVATE KEY-----\n",
        encoding="ascii",
    )
    private_key = run_powershell(f". {ps_literal(common)}; Assert-NoReleaseSecrets -Root {ps_literal(root)}")
    assert private_key.returncode != 0
    assert "forbidden private runtime state" in (private_key.stderr + private_key.stdout)


def test_migration_environment_uses_secret_file_allowlist_and_restores_process_env(tmp_path: Path) -> None:
    services = tmp_path / "services"
    services.mkdir()
    secrets = tmp_path / "private.psd1"
    secrets.write_text(
        "@{ Environment = @{ DATABASE_URL = 'postgresql+asyncpg://fake/db'; "
        "JWT_SECRET = 'must-not-load' }; TaskEnvironment = @{} }",
        encoding="utf-8",
    )
    common = NOTEBOOK / "release-common.ps1"
    command = (
        f". {ps_literal(common)}; $env:DATABASE_URL='original'; $env:JWT_SECRET='sentinel'; "
        f"$saved=Import-ReleaseMigrationEnvironment -SecretsPath {ps_literal(secrets)} "
        f"-ServicesRoot {ps_literal(services)}; "
        "if($env:DATABASE_URL -ne 'postgresql+asyncpg://fake/db'){exit 10}; "
        "if($env:JWT_SECRET -ne 'sentinel'){exit 11}; "
        "Restore-ReleaseMigrationEnvironment -Saved $saved; "
        "if($env:DATABASE_URL -ne 'original'){exit 12}"
    )
    completed = run_powershell(command)
    assert completed.returncode == 0, completed.stderr

    missing_database = tmp_path / "missing-database.psd1"
    missing_database.write_text("@{ Environment = @{}; TaskEnvironment = @{} }", encoding="utf-8")
    stale = run_powershell(
        f". {ps_literal(common)}; $env:DATABASE_URL='postgresql+asyncpg://stale/wrong'; "
        f"Import-ReleaseMigrationEnvironment -SecretsPath {ps_literal(missing_database)} "
        f"-ServicesRoot {ps_literal(services)}"
    )
    assert stale.returncode != 0
    assert "DATABASE_URL is missing" in (stale.stderr + stale.stdout)


def test_native_build_logs_do_not_pollute_prepare_success_stream() -> None:
    common = NOTEBOOK / "release-common.ps1"
    completed = run_powershell(
        f". {ps_literal(common)}; $result=@(& {{ "
        "Invoke-NativeLogged -FailureMessage 'failed' -Command { Write-Output 'build-log'; cmd.exe /c exit 0 }; "
        "Write-Output 'C:\\Services\\releases\\clipia-test' }); "
        "if($result.Count -ne 1 -or $result[0] -ne 'C:\\Services\\releases\\clipia-test'){exit 14}"
    )
    assert completed.returncode == 0, completed.stderr


def test_publish_preflights_every_task_before_migration_or_runtime_mutation() -> None:
    publish = read("publish-release.ps1")

    for task in (
        "Clipia-API",
        "Clipia-Beat",
        "Clipia-Control",
        "Clipia-Dispatch",
        "Clipia-RenderNotebook",
        "Clipia-Frontend",
        "Ops-Companion",
        "Archive",
        "Backup",
        "RestoreDrill",
        "RecoverData",
    ):
        assert task in publish
    assert publish.index("Assert-ServiceTasksExist") < publish.index("alembic upgrade head")
    assert publish.index("Suspend-ServiceTaskTriggers") < publish.index("alembic upgrade head")
    assert publish.index("Stop-ClipiaReleaseRuntime") < publish.index("alembic upgrade head")
    assert "[Parameter(Mandatory = $true)][string]$SecretsPath" in publish
    assert "Import-ReleaseMigrationEnvironment" in publish


def test_publish_is_mutexed_revision_checked_and_transactionally_restores_entry() -> None:
    publish = read("publish-release.ps1")
    common = read("release-common.ps1")

    assert "Global\\ClipiaAlwaysOn.ReleaseTransaction" in common
    assert "Enter-ReleaseMutex" in publish and "Exit-ReleaseMutex" in publish
    assert "Switch-ServiceJunction" in publish
    assert "$runtimeMutationStarted = $true" in publish
    assert "-TargetPath $entryTarget" in publish
    assert "Remove-ServiceJunction -ActivePath $active" in publish
    assert "ExpectedRevision $candidateInfo.Revision" in publish
    assert "$payload.git_sha -eq $ExpectedRevision" in common
    assert "http://127.0.0.1:8090/health/disk" in common
    assert "Wait-CeleryBeatContract" in common
    assert publish.index("Start-ClipiaReleaseRuntime") < publish.index("$publishedMarker =")
    assert "[switch]$AllowUnverifiedCurrentRelease" in publish
    assert "if (-not $entryRevision)" in publish
    assert "if (-not $AllowUnverifiedCurrentRelease)" in publish
    assert "one-time bootstrap switch" in publish
    assert "-ExpectedRevision $entryRevision" in publish


def test_primary_runtime_validates_listener_ownership_before_stop_and_after_start() -> None:
    common = read("release-common.ps1")

    for port in ("8005", "3003", "8090"):
        assert f"Port = {port}" in common
    assert "Get-ClipiaListenerSpecs" in common
    assert "Get-ClipiaListenerProcessIds" in common
    assert "Test-ProcessTreeCommandPattern" in common
    assert "ParentProcessId" in common
    assert "CommandLine" in common
    assert "unexpected process; refusing to trust or terminate it" in common
    stop_block = common.split("function Stop-ClipiaReleaseRuntime", 1)[1].split("function Invoke-ReleaseRetention", 1)[
        0
    ]
    assert stop_block.index("Get-ClipiaListenerProcessIds") < stop_block.index("Set-ServiceTasksState")
    assert stop_block.index("Set-ServiceTasksState") < stop_block.index("Stop-ClipiaRuntimeProcesses")
    start_block = common.split("function Start-ClipiaReleaseRuntime", 1)[1].split(
        "function Start-LegacyClipiaRuntime", 1
    )[0]
    assert "Get-ClipiaListenerProcessIds -ExpectedRoot $ActiveRoot -RequireAll" in start_block
    assert "if ($response.StatusCode -eq 200)" in common


def test_legacy_next_cli_listener_ownership_is_explicit_and_root_scoped() -> None:
    common = NOTEBOOK / "release-common.ps1"
    completed = run_powershell(
        f". {ps_literal(common)}; "
        "$root='C:\\Services\\clipia'; "
        "$strict=(Get-ClipiaListenerSpecs -ExpectedRoot $root | Where-Object Port -eq 3003).CommandPattern; "
        "$legacy=(Get-ClipiaListenerSpecs -ExpectedRoot $root -AllowLegacyFrontend | "
        "Where-Object Port -eq 3003).CommandPattern; "
        "$standalone='C:\\Services\\clipia\\frontend\\.next\\standalone\\server.js'; "
        '$ownedLegacy=\'"node"   "C:\\Services\\clipia\\frontend\\node_modules\\.bin\\\\..\\next\\dist\\bin\\next" start -p 3003\'; '
        '$outsideLegacy=\'"node"   "C:\\Services\\other\\frontend\\node_modules\\.bin\\\\..\\next\\dist\\bin\\next" start -p 3003\'; '
        "if($standalone -notmatch $strict -or $standalone -notmatch $legacy){exit 31}; "
        "if($ownedLegacy -match $strict){exit 32}; "
        "if($ownedLegacy -notmatch $legacy){exit 33}; "
        "if($outsideLegacy -match $legacy){exit 34}"
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_publish_enables_legacy_ownership_only_for_the_captured_legacy_target() -> None:
    publish = read("publish-release.ps1")
    common = read("release-common.ps1")

    assert "-AllowLegacyFrontend:$entryWasLegacy" in publish
    assert "$stopTarget = Get-JunctionTarget $active" in publish
    assert "$stopTargetIsLegacy = $entryWasLegacy -and $stopTarget -eq $entryTarget" in publish
    assert "-AllowLegacyFrontend:$stopTargetIsLegacy" in publish

    legacy_start = common.split("function Start-LegacyClipiaRuntime", 1)[1].split(
        "function Stop-ClipiaReleaseRuntime", 1
    )[0]
    strict_start = common.split("function Start-ClipiaReleaseRuntime", 1)[1].split(
        "function Start-LegacyClipiaRuntime", 1
    )[0]
    assert "Get-ClipiaListenerProcessIds -ExpectedRoot $ActiveRoot -RequireAll -AllowLegacyFrontend" in legacy_start
    assert "AllowLegacyFrontend" not in strict_start


def test_legacy_first_cut_rollback_is_explicit_captured_and_emergency_only() -> None:
    publish = read("publish-release.ps1")
    rollback = read("rollback-release.ps1")
    common = read("release-common.ps1")

    assert "$entryWasLegacy = $true" in publish
    assert "[switch]$AllowUnverifiedCurrentRelease" in publish
    assert "Start-LegacyClipiaRuntime" in publish
    assert "-ExpectedTarget $entryTarget" in publish
    legacy_start = common.split("function Start-LegacyClipiaRuntime", 1)[1].split(
        "function Stop-ClipiaReleaseRuntime", 1
    )[0]
    assert "Clipia-Beat" not in legacy_start
    assert "Get-JunctionTarget $ActiveRoot" in legacy_start
    assert "ExpectedTarget" in legacy_start
    assert "http://127.0.0.1:8005/health'" in legacy_start

    assert "[switch]$AllowUnverifiedPreviousRelease" in rollback
    assert '"$active.codex-previous"' in rollback
    assert '"$active.codex-next"' in rollback
    assert "Emergency legacy rollback requires the durable codex-previous pointer" in rollback
    assert "$legacyTarget -ne (Resolve-AbsolutePath $capturedPreviousTarget)" in rollback
    assert "restricted to the captured codex-previous target" in rollback
    assert "Captured previous target is verified; use normal rollback" in rollback
    assert "$capturedRollback = $true" in rollback
    assert "$targetInfo.Path -ne (Resolve-AbsolutePath $capturedPreviousTarget)" in rollback
    assert "Assert-ReleaseCandidate -CandidateRoot $recoveryCandidateTarget" in rollback
    assert "$recoveryCandidateTarget = Get-JunctionTarget $nextLink" in rollback
    assert "Restore-PreviousServiceJunction -ActivePath $active" in rollback
    assert "Start-LegacyClipiaRuntime" in rollback
    assert "rolled-back-legacy-emergency" in rollback
    assert "-RequirePublished" in rollback


def test_main_release_uses_an_owned_durable_clipia_transaction_lease() -> None:
    for name in ("publish-release.ps1", "rollback-release.ps1"):
        script = read(name)
        assert ".always-on-release-transaction.json" in script
        assert "schema_version = 1" in script
        assert "transaction_id = $transactionId" in script
        assert "scope = $Scope" in script
        assert "pid = [int]$PID" in script
        assert "process_started_at_utc" in script
        assert "created_at_utc" in script
        assert "New-ReleaseTransactionLease -ServicesRoot $services -Scope Clipia" in script
        assert script.index("New-ReleaseTransactionLease -ServicesRoot $services -Scope Clipia") < script.index(
            "Stop-ClipiaReleaseRuntime"
        )
        assert "Remove-OwnedReleaseTransactionLease -Lease $releaseLease" in script
        assert "current.transaction_id" in script
        assert "current.process_started_at_utc" in script
        assert script.index("Remove-OwnedReleaseTransactionLease -Lease $releaseLease") < script.index(
            "Exit-ReleaseMutex"
        )


def test_global_release_mutex_rejects_a_concurrent_transaction() -> None:
    common = NOTEBOOK / "release-common.ps1"
    holder_command = (
        f". {ps_literal(common)}; $mutex=Enter-ReleaseMutex -TimeoutSeconds 1; "
        "[Console]::Out.WriteLine('READY'); [Console]::Out.Flush(); "
        "Start-Sleep -Seconds 3; Exit-ReleaseMutex -Mutex $mutex"
    )
    holder = subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", holder_command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "READY"
        contender = run_powershell(
            f". {ps_literal(common)}; $mutex=Enter-ReleaseMutex -TimeoutSeconds 1; Exit-ReleaseMutex -Mutex $mutex"
        )
        assert contender.returncode != 0
        assert "already running" in (contender.stderr + contender.stdout)
    finally:
        try:
            holder.wait(timeout=6)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait(timeout=2)


def test_retention_only_prunes_verified_published_releases_and_protects_both_targets() -> None:
    publish = read("publish-release.ps1")
    common = read("release-common.ps1")

    assert "[ValidateRange(2, 20)][int]$KeepReleases = 3" in publish
    assert "-ProtectedTargets @((Get-JunctionTarget $active), $entryTarget)" in publish
    assert "PUBLISHED.json" in common
    assert "-RequirePublished" in common
    assert "$path -in $protected" in common
    assert "Remove-SafeReleaseTree" in common
    assert "Invalid or unverified trees stay quarantined" in common


def test_retention_keeps_active_previous_newest_and_unpublished_quarantine(tmp_path: Path) -> None:
    common = NOTEBOOK / "release-common.ps1"
    candidates: list[Path] = []
    releases: Path | None = None
    for index in range(6):
        release_root, candidate, revision = make_candidate(tmp_path / f"build-{index}", published=index < 5)
        if releases is None:
            releases = tmp_path / "services" / "releases"
            releases.mkdir(parents=True)
        moved = releases / f"clipia-{index}"
        candidate.rename(moved)
        candidates.append(moved)
        if index < 5:
            marker = moved / "PUBLISHED.json"
            marker.write_text(
                json.dumps({"revision": revision, "published_at": f"2026-07-17T12:0{index}:00Z"}),
                encoding="utf-8",
            )
            timestamp = time.time() + index
            os.utime(marker, (timestamp, timestamp))
    assert releases is not None
    command = (
        f". {ps_literal(common)}; Invoke-ReleaseRetention -ReleasesRoot {ps_literal(releases)} "
        f"-ProtectedTargets @({ps_literal(candidates[0])},{ps_literal(candidates[1])}) -KeepReleases 3"
    )
    completed = run_powershell(command)
    assert completed.returncode == 0, completed.stderr
    assert candidates[0].exists()  # active
    assert candidates[1].exists()  # previous
    assert candidates[4].exists()  # newest additional published release
    assert candidates[5].exists()  # unpublished quarantine is never eligible
    assert not candidates[2].exists()
    assert not candidates[3].exists()


def test_explicit_rollback_is_transactional_and_uses_target_release_parameter() -> None:
    rollback = read("rollback-release.ps1")

    assert "[Parameter(Mandatory = $true)][string]$TargetRelease" in rollback
    assert "TargetRoot" not in rollback
    assert "-RequirePublished" in rollback
    assert "Clipia-Beat" in rollback and "Clipia-Dispatch" in rollback and "Ops-Companion" in rollback
    assert "Suspend-ServiceTaskTriggers" in rollback
    assert "-TargetPath $entryTarget" in rollback
    assert "Remove-ServiceJunction -ActivePath $active" in rollback
    assert "ExpectedRevision $targetInfo.Revision" in rollback
    assert "Enter-ReleaseMutex" in rollback and "Exit-ReleaseMutex" in rollback


def test_require_published_rejects_unpublished_rollback_target(tmp_path: Path) -> None:
    releases, candidate, _ = make_candidate(tmp_path)
    common = NOTEBOOK / "release-common.ps1"
    command = (
        f". {ps_literal(common)}; Assert-ReleaseCandidate -CandidateRoot {ps_literal(candidate)} "
        f"-ReleasesRoot {ps_literal(releases)} -RequirePublished"
    )
    rejected = run_powershell(command)
    assert rejected.returncode != 0
    assert "never published successfully" in (rejected.stderr + rejected.stdout)

    (candidate / "PUBLISHED.json").write_text(
        json.dumps({"revision": "abcdef0123456789", "published_at": "2026-07-17T12:01:00Z"}),
        encoding="utf-8",
    )
    accepted = run_powershell(command)
    assert accepted.returncode == 0, accepted.stderr


def test_release_scripts_parse_without_execution() -> None:
    for name in (
        "release-common.ps1",
        "prepare-release.ps1",
        "publish-release.ps1",
        "rollback-release.ps1",
    ):
        path = NOTEBOOK / name
        command = (
            "$errors=$null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{path}',[ref]$null,[ref]$errors)>$null; "
            "if($errors.Count){$errors|ForEach-Object{Write-Error $_};exit 1}"
        )
        completed = run_powershell(command, timeout=20)
        assert completed.returncode == 0, completed.stderr
