from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.services import job_archive


def test_concrete_archive_adapters_exist_for_operational_wrapper() -> None:
    assert hasattr(job_archive, "RootedArchiveFileSystem")
    assert hasattr(job_archive, "RcloneCryptUploader")


def test_rclone_adapter_source_requires_cryptcheck_and_download_verification() -> None:
    source = Path(job_archive.__file__).read_text(encoding="utf-8")

    assert "cryptcheck" in source
    assert "copyto" in source
    assert "TemporaryDirectory" in source


def test_rclone_crypt_adapter_cryptchecks_and_downloads_exact_bytes(tmp_path: Path) -> None:
    local_root = tmp_path / "storage"
    local_root.mkdir()
    artifact = local_root / "jobs" / "one" / "final.mp4"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"verified-video")
    remote: dict[str, bytes] = {}
    commands: list[list[str]] = []

    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(arguments)
        command = arguments[1]
        if command == "copyto":
            source, destination = arguments[2], arguments[3]
            if source.startswith("archive-crypt:"):
                Path(destination).write_bytes(remote[source])
            else:
                remote[destination] = Path(source).read_bytes()
        return subprocess.CompletedProcess(arguments, 0, b"", b"")

    filesystem = job_archive.RootedArchiveFileSystem(local_root)
    uploader = job_archive.RcloneCryptUploader(filesystem, "archive-crypt:", runner=runner)
    uploader.copy("jobs/one/final.mp4", "archives/one/version/artifacts/final.mp4")
    uploader.verify_file(
        "jobs/one/final.mp4",
        "archives/one/version/artifacts/final.mp4",
        expected_size=14,
        expected_sha256=filesystem.sha256("jobs/one/final.mp4"),
    )

    assert any(command[1] == "cryptcheck" for command in commands)
    assert sum(command[1] == "copyto" for command in commands) == 2


def test_rclone_download_verification_rejects_corrupted_remote_bytes(tmp_path: Path) -> None:
    local_root = tmp_path / "storage"
    local_root.mkdir()
    artifact = local_root / "final.mp4"
    artifact.write_bytes(b"good")
    remote: dict[str, bytes] = {}

    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if arguments[1] == "copyto":
            source, destination = arguments[2], arguments[3]
            if source.startswith("archive-crypt:"):
                Path(destination).write_bytes(remote[source])
            else:
                remote[destination] = Path(source).read_bytes()
        return subprocess.CompletedProcess(arguments, 0, b"", b"")

    filesystem = job_archive.RootedArchiveFileSystem(local_root)
    uploader = job_archive.RcloneCryptUploader(filesystem, "archive-crypt:", runner=runner)
    remote_path = "archives/one/version/artifacts/final.mp4"
    uploader.copy("final.mp4", remote_path)
    remote[f"archive-crypt:/{remote_path}"] = b"evil"

    with pytest.raises(RuntimeError, match="download verification"):
        uploader.verify_file(
            "final.mp4",
            remote_path,
            expected_size=4,
            expected_sha256=filesystem.sha256("final.mp4"),
        )


def test_rooted_filesystem_rejects_paths_outside_storage(tmp_path: Path) -> None:
    root = tmp_path / "storage"
    root.mkdir()
    filesystem = job_archive.RootedArchiveFileSystem(root)

    with pytest.raises(job_archive.InvalidArchivePath):
        filesystem.resolve("../outside.txt")
