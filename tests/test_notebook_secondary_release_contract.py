from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "scripts" / "notebook"


def read(name: str) -> str:
    return (NOTEBOOK / name).read_text(encoding="utf-8")


def ps_literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def run_powershell(command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def make_status_candidate(tmp_path: Path, *, published: bool = False) -> tuple[Path, Path, str]:
    releases = tmp_path / "services" / "releases"
    candidate = releases / "clipia-status-page-test"
    revision = "abcdef0123456789"
    files = {
        "SOURCE_REVISION": revision,
        "DEPLOY_REVISION": revision,
        "apps/api/status-page.exe": "executable",
        "apps/api/config.yaml": "services: []\n",
    }
    for relative, content in files.items():
        target = candidate / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    manifest = {
        "schema_version": 1,
        "service": "StatusPage",
        "revision": revision,
        "created_at": "2026-07-17T12:00:00Z",
        "critical_files": [
            {
                "path": str(path.relative_to(candidate)).replace("/", "\\"),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in sorted(candidate.rglob("*"))
            if path.is_file()
        ],
    }
    (candidate / "RELEASE-MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    if published:
        (candidate / "PUBLISHED.json").write_text(
            json.dumps({"service": "StatusPage", "revision": revision, "published_at": "2026-07-17T12:01:00Z"}),
            encoding="utf-8",
        )
    return releases, candidate, revision


def test_secondary_candidate_validates_service_revision_complete_hashes_and_marker(tmp_path: Path) -> None:
    releases, candidate, revision = make_status_candidate(tmp_path, published=True)
    common = NOTEBOOK / "secondary-release-common.ps1"
    command = (
        f". {ps_literal(common)}; "
        f"$result=Assert-SecondaryReleaseCandidate -CandidateRoot {ps_literal(candidate)} "
        f"-ReleasesRoot {ps_literal(releases)} -Service StatusPage -RequirePublished; "
        f"if($result.Revision -ne '{revision}'){{exit 9}}"
    )
    valid = run_powershell(command)
    assert valid.returncode == 0, valid.stderr

    (candidate / "apps" / "api" / "status-page.exe").write_text("tampered", encoding="utf-8")
    tampered = run_powershell(command)
    assert tampered.returncode != 0
    assert "hash verification failed" in (tampered.stdout + tampered.stderr)


def test_seal_secondary_release_builds_an_atomic_complete_manifest(tmp_path: Path) -> None:
    releases, candidate, revision = make_status_candidate(tmp_path)
    for name in ("DEPLOY_REVISION", "RELEASE-MANIFEST.json"):
        (candidate / name).unlink()
    seal = NOTEBOOK / "seal-secondary-release.ps1"
    completed = run_powershell(
        f"& {ps_literal(seal)} -Service StatusPage -CandidateRoot {ps_literal(candidate)} "
        f"-Revision {revision} -ServicesRoot {ps_literal(releases.parent)} -Confirm:$false"
    )
    assert completed.returncode == 0, completed.stderr
    manifest = json.loads((candidate / "RELEASE-MANIFEST.json").read_text(encoding="utf-8-sig"))
    assert manifest["service"] == "StatusPage"
    assert manifest["revision"] == revision
    assert {entry["path"] for entry in manifest["critical_files"]} == {
        "SOURCE_REVISION",
        "DEPLOY_REVISION",
        "apps\\api\\status-page.exe",
        "apps\\api\\config.yaml",
    }
    assert not list(releases.glob(".secondary-manifest-*.tmp"))


def test_seal_secondary_release_refuses_to_relabel_source_revision(tmp_path: Path) -> None:
    releases, candidate, revision = make_status_candidate(tmp_path)
    (candidate / "DEPLOY_REVISION").unlink()
    (candidate / "RELEASE-MANIFEST.json").unlink()
    (candidate / "SOURCE_REVISION").write_text("deadbeef", encoding="utf-8")
    seal = NOTEBOOK / "seal-secondary-release.ps1"
    completed = run_powershell(
        f"& {ps_literal(seal)} -Service StatusPage -CandidateRoot {ps_literal(candidate)} "
        f"-Revision {revision} -ServicesRoot {ps_literal(releases.parent)} -Confirm:$false"
    )
    assert completed.returncode != 0
    assert "SOURCE_REVISION does not match" in (completed.stdout + completed.stderr)
    assert not (candidate / "DEPLOY_REVISION").exists()


def test_secondary_candidate_rejects_wrong_service_and_noncanonical_release_name(tmp_path: Path) -> None:
    releases, candidate, _ = make_status_candidate(tmp_path)
    common = NOTEBOOK / "secondary-release-common.ps1"
    wrong_service = run_powershell(
        f". {ps_literal(common)}; Assert-SecondaryReleaseCandidate "
        f"-CandidateRoot {ps_literal(candidate)} -ReleasesRoot {ps_literal(releases)} -Service Traco"
    )
    assert wrong_service.returncode != 0

    renamed = releases / "status-page-unsafe"
    candidate.rename(renamed)
    wrong_name = run_powershell(
        f". {ps_literal(common)}; Assert-SecondaryReleaseCandidate "
        f"-CandidateRoot {ps_literal(renamed)} -ReleasesRoot {ps_literal(releases)} -Service StatusPage"
    )
    assert wrong_name.returncode != 0
    assert "direct clipia-status-page-* child" in (wrong_name.stdout + wrong_name.stderr)


def test_secondary_publish_and_rollback_are_transactional_and_service_scoped() -> None:
    common = read("secondary-release-common.ps1")
    seal = read("seal-secondary-release.ps1")
    publish = read("publish-secondary-release.ps1")
    rollback = read("rollback-secondary-release.ps1")

    assert "Enter-ReleaseMutex" in seal and "Exit-ReleaseMutex" in seal
    assert "Get-FileHash" in seal and "RELEASE-MANIFEST.json" in seal
    assert "Assert-SecondaryReleaseCandidate" in seal
    assert "Enter-ReleaseMutex" in publish and "Exit-ReleaseMutex" in publish
    assert "Enter-ReleaseMutex" in rollback and "Exit-ReleaseMutex" in rollback
    for script in (publish, rollback):
        assert "New-SecondaryReleaseTransactionLease" in script
        assert "Remove-OwnedSecondaryReleaseTransactionLease" in script
        assert script.index("New-SecondaryReleaseTransactionLease") < script.index("Stop-SecondaryRuntime")
        assert script.index("Remove-OwnedSecondaryReleaseTransactionLease") < script.index("Exit-ReleaseMutex")
    assert "Switch-ServiceJunction" in publish and "Switch-ServiceJunction" in rollback
    assert "Restore-SecondaryEntryRelease" in publish and "Restore-SecondaryEntryRelease" in rollback
    assert "-RequirePublished" in rollback
    assert "PUBLISHED.json" in publish
    assert publish.index("Start-SecondaryRuntime") < publish.index("$marker =")

    for task in ("StatusPage", "Traco-Stack"):
        assert task in common
    for port in ("8000", "8010", "3010", "3011"):
        assert port in common
    for contract in (
        "http://127.0.0.1:8000/api/health",
        "http://127.0.0.1:8010/health",
        "http://127.0.0.1:3010/app/api/health/deep",
        "http://127.0.0.1:3011/",
    ):
        assert contract in common
    assert "owned by an unexpected process; refusing to terminate it" in common
    assert "task exited after its HTTP contracts became ready" in common
    listener_check = common.index("[void](Get-SecondaryListenerProcessIds -Spec $Spec)")
    task_stop = common.index("Set-ServiceTasksState -TaskNames @($Spec.TaskName) -State Stop")
    assert listener_check < task_stop
    assert "-ProtectedTargets @((Get-JunctionTarget $active), $entryTarget)" in publish


def test_secondary_release_lease_is_owned_fresh_and_not_removed_by_an_impostor(tmp_path: Path) -> None:
    services = tmp_path / "services"
    services.mkdir()
    common = NOTEBOOK / "secondary-release-common.ps1"
    command = (
        f". {ps_literal(common)}; "
        f"$owner=New-SecondaryReleaseTransactionLease -ServicesRoot {ps_literal(services)} -Scope Traco; "
        "$payload=Get-Content -LiteralPath $owner.Path -Raw|ConvertFrom-Json; "
        "if($payload.schema_version -ne 1 -or $payload.scope -ne 'Traco' -or "
        "$payload.pid -ne $PID -or -not $payload.transaction_id -or "
        "-not $payload.process_started_at_utc -or -not $payload.created_at_utc){exit 20}; "
        "$impostor=[pscustomobject]@{Path=$owner.Path;TransactionId='wrong';Pid=$owner.Pid;"
        "ProcessStartedAtUtc=$owner.ProcessStartedAtUtc}; "
        "Remove-OwnedSecondaryReleaseTransactionLease -LeaseOwner $impostor; "
        "if(-not (Test-Path -LiteralPath $owner.Path)){exit 21}; "
        "$blocked=$false; try{New-SecondaryReleaseTransactionLease "
        f"-ServicesRoot {ps_literal(services)} -Scope StatusPage|Out-Null}}catch{{$blocked=$true}}; "
        "if(-not $blocked){exit 22}; "
        "Remove-OwnedSecondaryReleaseTransactionLease -LeaseOwner $owner; "
        "if(Test-Path -LiteralPath $owner.Path){exit 23}"
    )
    completed = run_powershell(command)
    assert completed.returncode == 0, completed.stderr


def test_secondary_retention_keeps_active_previous_newest_and_other_services(tmp_path: Path) -> None:
    releases = tmp_path / "services" / "releases"
    releases.mkdir(parents=True)
    candidates: list[Path] = []
    for index in range(5):
        _, candidate, revision = make_status_candidate(tmp_path / f"build-{index}", published=True)
        moved = releases / f"clipia-status-page-{index}"
        candidate.rename(moved)
        marker = moved / "PUBLISHED.json"
        marker.write_text(
            json.dumps({"service": "StatusPage", "revision": revision, "published_at": f"2026-07-17T12:0{index}:00Z"}),
            encoding="utf-8",
        )
        timestamp = time.time() + index
        os.utime(marker, (timestamp, timestamp))
        candidates.append(moved)

    unrelated = releases / "clipia-traco-unrelated"
    unrelated.mkdir()
    common = NOTEBOOK / "secondary-release-common.ps1"
    completed = run_powershell(
        f". {ps_literal(common)}; $spec=Get-SecondaryServiceSpec -Service StatusPage -TaskPrefix AlwaysOn; "
        f"Invoke-SecondaryReleaseRetention -ReleasesRoot {ps_literal(releases)} -Spec $spec "
        f"-ProtectedTargets @({ps_literal(candidates[0])},{ps_literal(candidates[1])}) -KeepReleases 3"
    )
    assert completed.returncode == 0, completed.stderr
    assert candidates[0].exists()
    assert candidates[1].exists()
    assert candidates[4].exists()
    assert not candidates[2].exists()
    assert not candidates[3].exists()
    assert unrelated.exists()


def test_secondary_release_scripts_parse_without_execution() -> None:
    for name in (
        "secondary-release-common.ps1",
        "seal-secondary-release.ps1",
        "publish-secondary-release.ps1",
        "rollback-secondary-release.ps1",
    ):
        path = NOTEBOOK / name
        command = (
            "$errors=$null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{path}',[ref]$null,[ref]$errors)>$null; "
            "if($errors.Count){$errors|ForEach-Object{Write-Error $_};exit 1}"
        )
        completed = run_powershell(command)
        assert completed.returncode == 0, completed.stderr
