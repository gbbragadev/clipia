from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal, Protocol, cast

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import JobArchive

ArchiveState = Literal["pending", "uploaded", "verified", "purged", "failed"]
RetentionClass = Literal["final", "intermediate"]

FINAL_RETENTION = timedelta(days=90)
INTERMEDIATE_RETENTION = timedelta(days=30)
ARCHIVE_LEASE = timedelta(hours=1)
PURGE_LEASE = timedelta(minutes=15)
TERMINAL_ARCHIVE_STATES = frozenset({"verified", "purged"})


class InvalidArchivePath(ValueError):
    """Raised before side effects when a manifest path is unsafe."""


class ArchiveLeaseLost(RuntimeError):
    """Raised when another process owns the durable archive or purge lease."""


@dataclass(frozen=True)
class ArchiveArtifact:
    relative_path: str
    retention_class: RetentionClass


@dataclass(frozen=True)
class ArtifactManifest:
    relative_path: str
    retention_class: RetentionClass
    size: int
    sha256: str

    def as_dict(self) -> dict[str, str | int]:
        return {
            "relative_path": self.relative_path,
            "retention_class": self.retention_class,
            "size": self.size,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> ArtifactManifest:
        retention_class = _parse_retention_class(payload.get("retention_class"))
        relative_path = _validate_relative_path(str(payload["relative_path"]))
        size = payload.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError("archive artifact size must be a non-negative integer")
        return cls(
            relative_path=relative_path,
            retention_class=retention_class,
            size=size,
            sha256=_validate_sha256(str(payload["sha256"])),
        )


@dataclass(frozen=True)
class ArchiveManifest:
    job_id: uuid.UUID
    archived_at: datetime
    application_commit: str
    artifacts: tuple[ArtifactManifest, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "job_id": str(self.job_id),
            "archived_at": _format_utc(self.archived_at),
            "application_commit": self.application_commit,
            "artifacts": [artifact.as_dict() for artifact in self.artifacts],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> ArchiveManifest:
        artifacts = payload.get("artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            raise ValueError("archive manifest artifacts must be a non-empty list")
        if not all(isinstance(item, dict) for item in artifacts):
            raise ValueError("every archive manifest artifact must be an object")
        application_commit = payload.get("application_commit")
        if not isinstance(application_commit, str) or not application_commit.strip():
            raise ValueError("archive manifest application commit is required")
        archived_at = datetime.fromisoformat(str(payload["archived_at"]).replace("Z", "+00:00"))
        return cls(
            job_id=uuid.UUID(str(payload["job_id"])),
            archived_at=_as_utc(archived_at),
            application_commit=application_commit,
            artifacts=tuple(ArtifactManifest.from_dict(cast(dict[str, object], item)) for item in artifacts),
        )


@dataclass(frozen=True)
class ArchiveRecord:
    job_id: uuid.UUID
    state: ArchiveState
    remote_manifest_path: str | None
    manifest: ArchiveManifest | None
    attempt_count: int
    uploaded_at: datetime | None
    verified_at: datetime | None
    purged_at: datetime | None
    purged_paths: tuple[str, ...]
    lease_token: uuid.UUID | None
    lease_until: datetime | None
    purge_pending_path: str | None
    last_error: str | None
    updated_at: datetime


@dataclass(frozen=True)
class ArchiveClaim:
    acquired: bool
    record: ArchiveRecord


@dataclass(frozen=True)
class RemoteObject:
    """Compatibility value for non-rclone test uploaders."""

    size: int
    sha256: str


class ArchiveFileSystem(Protocol):
    def size(self, relative_path: str) -> int: ...

    def exists(self, relative_path: str) -> bool: ...

    def delete(self, relative_path: str) -> None: ...


class ArchiveUploader(Protocol):
    def copy(self, relative_path: str, remote_path: str) -> None: ...

    def write(self, remote_path: str, payload: bytes) -> None: ...

    def verify_file(
        self,
        relative_path: str,
        remote_path: str,
        *,
        expected_size: int,
        expected_sha256: str,
    ) -> None: ...

    def verify_payload(self, remote_path: str, payload: bytes) -> None: ...


class ArchiveRepository(Protocol):
    async def get(self, job_id: uuid.UUID) -> ArchiveRecord | None: ...

    async def claim_archive(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        claimed_at: datetime,
        lease_until: datetime,
    ) -> ArchiveClaim: ...

    async def save_prepared(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        remote_manifest_path: str,
        manifest: ArchiveManifest,
        prepared_at: datetime,
    ) -> ArchiveRecord: ...

    async def save_uploaded(self, job_id: uuid.UUID, token: uuid.UUID, uploaded_at: datetime) -> ArchiveRecord: ...

    async def save_verified(self, job_id: uuid.UUID, token: uuid.UUID, verified_at: datetime) -> ArchiveRecord: ...

    async def save_failed(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        error: str,
        failed_at: datetime,
    ) -> ArchiveRecord: ...

    async def claim_purge_path(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        claimed_at: datetime,
        lease_until: datetime,
    ) -> ArchiveClaim: ...

    async def complete_purge_path(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        *,
        fully_purged: bool,
        purged_at: datetime,
    ) -> ArchiveRecord: ...

    async def invalidate_changed_artifact(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        reason: str,
        detected_at: datetime,
    ) -> ArchiveRecord: ...


class RootedArchiveFileSystem:
    """Filesystem boundary that resolves every artifact inside one immutable root."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError(f"archive root is not a directory: {self.root}")

    def size(self, relative_path: str) -> int:
        path = self.resolve(relative_path)
        if not path.is_file():
            raise FileNotFoundError(path)
        return path.stat().st_size

    def exists(self, relative_path: str) -> bool:
        return self.resolve(relative_path).is_file()

    def delete(self, relative_path: str) -> None:
        path = self.resolve(relative_path)
        if path.exists() and not path.is_file():
            raise IsADirectoryError(path)
        path.unlink(missing_ok=True)

    def sha256(self, relative_path: str) -> str:
        digest = hashlib.sha256()
        with self.resolve(relative_path).open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def write_bytes(self, relative_path: str, payload: bytes) -> None:
        destination = self.resolve(relative_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            temporary.write(payload)
            temporary_path = Path(temporary.name)
        os.replace(temporary_path, destination)

    def iter_files(self, relative_directory: str) -> tuple[str, ...]:
        directory = self.resolve(relative_directory)
        if not directory.exists():
            return ()
        if not directory.is_dir():
            raise NotADirectoryError(directory)
        files: list[str] = []
        for path in directory.rglob("*"):
            if path.is_file():
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(self.root):
                    raise InvalidArchivePath(f"artifact escaped archive root: {path}")
                files.append(resolved.relative_to(self.root).as_posix())
        return tuple(sorted(files))

    def resolve(self, relative_path: str) -> Path:
        safe_path = _validate_relative_path(relative_path)
        candidate = (self.root / Path(*PurePosixPath(safe_path).parts)).resolve(strict=False)
        if not candidate.is_relative_to(self.root):
            raise InvalidArchivePath(f"artifact escaped archive root: {relative_path!r}")
        return candidate


class RcloneCryptUploader:
    """Concrete rclone-crypt adapter with cryptcheck plus downloaded-byte verification."""

    def __init__(
        self,
        filesystem: RootedArchiveFileSystem,
        crypt_remote: str,
        *,
        executable: str = "rclone",
        runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
    ) -> None:
        if not crypt_remote or ":" not in crypt_remote:
            raise ValueError("CLIPIA_RCLONE_CRYPT_REMOTE must name a configured crypt remote")
        self._filesystem = filesystem
        self._crypt_remote = crypt_remote.rstrip("/")
        self._executable = executable
        self._runner = runner

    def copy(self, relative_path: str, remote_path: str) -> None:
        local_path = self._filesystem.resolve(relative_path)
        self._execute("copyto", str(local_path), self._remote(remote_path))

    def write(self, remote_path: str, payload: bytes) -> None:
        with NamedTemporaryFile(delete=False, suffix=".json") as temporary:
            temporary.write(payload)
            temporary_path = Path(temporary.name)
        try:
            self._execute("copyto", str(temporary_path), self._remote(remote_path))
        finally:
            temporary_path.unlink(missing_ok=True)

    def verify_file(
        self,
        relative_path: str,
        remote_path: str,
        *,
        expected_size: int,
        expected_sha256: str,
    ) -> None:
        local_path = self._filesystem.resolve(relative_path)
        self._verify_path(local_path, remote_path, expected_size, expected_sha256)

    def verify_payload(self, remote_path: str, payload: bytes) -> None:
        with TemporaryDirectory(prefix="clipia-manifest-verify-") as temporary_directory:
            temporary_path = Path(temporary_directory) / PurePosixPath(remote_path).name
            temporary_path.write_bytes(payload)
            self._verify_path(
                temporary_path,
                remote_path,
                len(payload),
                hashlib.sha256(payload).hexdigest(),
            )

    def _verify_path(self, local_path: Path, remote_path: str, expected_size: int, expected_hash: str) -> None:
        remote = self._remote(remote_path)
        remote_parent, remote_name = remote.rsplit("/", 1)
        if local_path.name != remote_name:
            raise ValueError("cryptcheck source and destination filenames must match")
        self._execute(
            "cryptcheck",
            str(local_path.parent),
            remote_parent,
            "--one-way",
            "--include",
            f"/{remote_name}",
        )
        with TemporaryDirectory(prefix="clipia-rclone-verify-") as temporary_directory:
            downloaded = Path(temporary_directory) / "downloaded.bin"
            self._execute("copyto", remote, str(downloaded))
            actual_size = downloaded.stat().st_size
            actual_hash = _sha256_path(downloaded)
        if actual_size != expected_size:
            raise RuntimeError(f"download verification size mismatch for {remote_path}")
        if actual_hash != _validate_sha256(expected_hash):
            raise RuntimeError(f"download verification SHA-256 mismatch for {remote_path}")

    def _remote(self, remote_path: str) -> str:
        return f"{self._crypt_remote}/{_validate_relative_path(remote_path)}"

    def _execute(self, *arguments: str) -> None:
        completed = self._runner(
            [self._executable, *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", errors="replace")[-500:] if completed.stderr else ""
            raise RuntimeError(f"rclone {arguments[0]} failed ({completed.returncode}): {stderr}")


class ArchiveService:
    """Idempotent archive and crash-resumable purge lifecycle."""

    def __init__(
        self,
        *,
        repository: ArchiveRepository,
        filesystem: ArchiveFileSystem,
        uploader: ArchiveUploader,
        clock: Callable[[], datetime],
        hash_file: Callable[[str], str],
        remote_root: str,
        token_factory: Callable[[], uuid.UUID] = uuid.uuid4,
    ) -> None:
        self._repository = repository
        self._filesystem = filesystem
        self._uploader = uploader
        self._clock = clock
        self._hash_file = hash_file
        self._remote_root = _validate_relative_path(remote_root.strip("/"))
        self._token_factory = token_factory

    async def archive(
        self,
        job_id: uuid.UUID,
        artifacts: Sequence[ArchiveArtifact],
        *,
        application_commit: str,
    ) -> ArchiveRecord:
        safe_artifacts = tuple(_validate_artifact(artifact) for artifact in artifacts)
        if not safe_artifacts:
            raise ValueError("at least one archive artifact is required")
        if not application_commit.strip():
            raise ValueError("application commit is required")

        claimed_at = _as_utc(self._clock())
        token = self._token_factory()
        claim = await self._repository.claim_archive(
            job_id,
            token,
            claimed_at,
            claimed_at + ARCHIVE_LEASE,
        )
        if not claim.acquired:
            return claim.record

        try:
            if claim.record.manifest is None:
                manifest = self._build_manifest(job_id, safe_artifacts, application_commit, claimed_at)
                remote_manifest_path = f"{self._version_root(manifest)}/manifest.json"
                prepared = await self._repository.save_prepared(
                    job_id,
                    token,
                    remote_manifest_path,
                    manifest,
                    _as_utc(self._clock()),
                )
                manifest = cast(ArchiveManifest, prepared.manifest)
            else:
                manifest = claim.record.manifest
                remote_manifest_path = self._validate_resume(
                    claim.record,
                    safe_artifacts,
                    application_commit,
                )

            version_root = remote_manifest_path.removesuffix("/manifest.json")
            for artifact in manifest.artifacts:
                self._uploader.copy(
                    artifact.relative_path,
                    f"{version_root}/artifacts/{artifact.relative_path}",
                )

            manifest_payload = _serialize_manifest(manifest)
            self._uploader.write(remote_manifest_path, manifest_payload)
            await self._repository.save_uploaded(job_id, token, _as_utc(self._clock()))

            for artifact in manifest.artifacts:
                self._uploader.verify_file(
                    artifact.relative_path,
                    f"{version_root}/artifacts/{artifact.relative_path}",
                    expected_size=artifact.size,
                    expected_sha256=artifact.sha256,
                )
            self._uploader.verify_payload(remote_manifest_path, manifest_payload)
            return await self._repository.save_verified(job_id, token, _as_utc(self._clock()))
        except Exception as exc:
            try:
                return await self._repository.save_failed(
                    job_id,
                    token,
                    str(exc),
                    _as_utc(self._clock()),
                )
            except ArchiveLeaseLost:
                latest = await self._repository.get(job_id)
                if latest is None:
                    raise
                return latest

    async def purge_eligible(self, job_id: uuid.UUID) -> tuple[str, ...]:
        record = await self._repository.get(job_id)
        if record is None or record.state != "verified" or record.manifest is None or record.verified_at is None:
            return ()

        now = _as_utc(self._clock())
        age = now - _as_utc(record.verified_at)
        already_purged = set(record.purged_paths)
        retention_eligible = [
            artifact.relative_path
            for artifact in record.manifest.artifacts
            if artifact.relative_path not in already_purged and age >= _retention_for(artifact.retention_class)
        ]
        if record.purge_pending_path in retention_eligible:
            retention_eligible.remove(cast(str, record.purge_pending_path))
            retention_eligible.insert(0, cast(str, record.purge_pending_path))

        deleted: list[str] = []
        artifacts_by_path = {artifact.relative_path: artifact for artifact in record.manifest.artifacts}
        for relative_path in retention_eligible:
            artifact = artifacts_by_path[relative_path]
            if record.purge_pending_path == relative_path and not self._filesystem.exists(relative_path):
                continue
            mismatch = self._local_mismatch(artifact)
            if mismatch is None:
                continue
            claimed_at = _as_utc(self._clock())
            token = self._token_factory()
            claim = await self._repository.claim_purge_path(
                job_id,
                relative_path,
                token,
                claimed_at,
                claimed_at + PURGE_LEASE,
            )
            if claim.acquired:
                await self._invalidate_and_rearchive(
                    job_id,
                    relative_path,
                    token,
                    mismatch,
                    record,
                )
            return ()

        all_paths = tuple(artifact.relative_path for artifact in record.manifest.artifacts)
        for relative_path in retention_eligible:
            claimed_at = _as_utc(self._clock())
            token = self._token_factory()
            claim = await self._repository.claim_purge_path(
                job_id,
                relative_path,
                token,
                claimed_at,
                claimed_at + PURGE_LEASE,
            )
            if not claim.acquired:
                break
            if self._filesystem.exists(relative_path):
                mismatch = self._local_mismatch(artifacts_by_path[relative_path])
                if mismatch is not None:
                    await self._invalidate_and_rearchive(
                        job_id,
                        relative_path,
                        token,
                        mismatch,
                        record,
                    )
                    break
                self._filesystem.delete(relative_path)
                deleted.append(relative_path)
            completed_paths = set(claim.record.purged_paths)
            completed_paths.add(relative_path)
            await self._repository.complete_purge_path(
                job_id,
                relative_path,
                token,
                fully_purged=all(path in completed_paths for path in all_paths),
                purged_at=_as_utc(self._clock()),
            )
        return tuple(deleted)

    async def _invalidate_and_rearchive(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        reason: str,
        record: ArchiveRecord,
    ) -> None:
        manifest = cast(ArchiveManifest, record.manifest)
        await self._repository.invalidate_changed_artifact(
            job_id,
            relative_path,
            token,
            reason,
            _as_utc(self._clock()),
        )
        current_artifacts = tuple(
            ArchiveArtifact(artifact.relative_path, artifact.retention_class)
            for artifact in manifest.artifacts
            if self._filesystem.exists(artifact.relative_path)
        )
        if current_artifacts:
            await self.archive(
                job_id,
                current_artifacts,
                application_commit=manifest.application_commit,
            )

    def _local_mismatch(self, artifact: ArtifactManifest) -> str | None:
        if not self._filesystem.exists(artifact.relative_path):
            return f"local artifact changed after verification: missing {artifact.relative_path}"
        if self._filesystem.size(artifact.relative_path) != artifact.size:
            return f"local artifact changed after verification: size mismatch for {artifact.relative_path}"
        if _validate_sha256(self._hash_file(artifact.relative_path)) != artifact.sha256:
            return f"local artifact changed after verification: SHA-256 mismatch for {artifact.relative_path}"
        return None

    def _build_manifest(
        self,
        job_id: uuid.UUID,
        artifacts: tuple[ArchiveArtifact, ...],
        application_commit: str,
        archived_at: datetime,
    ) -> ArchiveManifest:
        return ArchiveManifest(
            job_id=job_id,
            archived_at=archived_at,
            application_commit=application_commit,
            artifacts=tuple(
                ArtifactManifest(
                    relative_path=artifact.relative_path,
                    retention_class=artifact.retention_class,
                    size=self._filesystem.size(artifact.relative_path),
                    sha256=_validate_sha256(self._hash_file(artifact.relative_path)),
                )
                for artifact in artifacts
            ),
        )

    def _validate_resume(
        self,
        record: ArchiveRecord,
        artifacts: tuple[ArchiveArtifact, ...],
        application_commit: str,
    ) -> str:
        manifest = cast(ArchiveManifest, record.manifest)
        if manifest.job_id != record.job_id or manifest.application_commit != application_commit:
            raise ValueError("persisted archive manifest does not match this job/application commit")
        supplied = tuple((artifact.relative_path, artifact.retention_class) for artifact in artifacts)
        persisted = tuple((artifact.relative_path, artifact.retention_class) for artifact in manifest.artifacts)
        if supplied != persisted:
            raise ValueError("persisted archive manifest artifact set changed during retry")
        for artifact in manifest.artifacts:
            if self._filesystem.size(artifact.relative_path) != artifact.size:
                raise ValueError(f"local artifact size changed during archive retry: {artifact.relative_path}")
            if _validate_sha256(self._hash_file(artifact.relative_path)) != artifact.sha256:
                raise ValueError(f"local artifact hash changed during archive retry: {artifact.relative_path}")
        expected_path = f"{self._version_root(manifest)}/manifest.json"
        if record.remote_manifest_path != expected_path:
            raise ValueError("persisted archive manifest path/version is inconsistent")
        return expected_path

    def _version_root(self, manifest: ArchiveManifest) -> str:
        timestamp = manifest.archived_at.strftime("%Y%m%dT%H%M%SZ")
        return f"{self._remote_root}/{manifest.job_id}/{timestamp}"


class SqlAlchemyJobArchiveRepository:
    """SQLAlchemy adapter with row locking, leases, and terminal-state guards."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, job_id: uuid.UUID) -> ArchiveRecord | None:
        row = await self._find(job_id)
        return _record_from_row(row) if row is not None else None

    async def claim_archive(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        claimed_at: datetime,
        lease_until: datetime,
    ) -> ArchiveClaim:
        for _attempt in range(2):
            row = await self._find(job_id, for_update=True)
            if row is None:
                row = JobArchive(
                    job_id=job_id,
                    state="pending",
                    attempt_count=1,
                    lease_token=token,
                    lease_until=lease_until,
                    updated_at=claimed_at,
                )
                self._session.add(row)
                try:
                    return ArchiveClaim(True, await self._commit(row))
                except IntegrityError:
                    await self._session.rollback()
                    continue
            record = _record_from_row(row)
            if record.state in TERMINAL_ARCHIVE_STATES or _lease_active(record, claimed_at):
                await self._session.rollback()
                return ArchiveClaim(False, record)
            row.state = "pending"
            row.attempt_count += 1
            row.lease_token = token
            row.lease_until = lease_until
            row.purge_pending_path = None
            row.last_error = None
            row.updated_at = claimed_at
            return ArchiveClaim(True, await self._commit(row))
        row = await self._require(job_id)
        record = _record_from_row(row)
        await self._session.rollback()
        return ArchiveClaim(False, record)

    async def save_prepared(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        remote_manifest_path: str,
        manifest: ArchiveManifest,
        prepared_at: datetime,
    ) -> ArchiveRecord:
        row = await self._owned(job_id, token)
        if row.manifest is not None or row.remote_manifest_path is not None:
            if row.manifest != manifest.as_dict() or row.remote_manifest_path != remote_manifest_path:
                await self._session.rollback()
                raise ValueError("archive version was already prepared with different metadata")
        else:
            row.manifest = manifest.as_dict()
            row.remote_manifest_path = remote_manifest_path
        row.updated_at = prepared_at
        return await self._commit(row)

    async def save_uploaded(self, job_id: uuid.UUID, token: uuid.UUID, uploaded_at: datetime) -> ArchiveRecord:
        row = await self._owned(job_id, token)
        if row.manifest is None or row.remote_manifest_path is None:
            await self._session.rollback()
            raise ValueError("archive manifest must be prepared before upload")
        row.state = "uploaded"
        row.uploaded_at = uploaded_at
        row.updated_at = uploaded_at
        return await self._commit(row)

    async def save_verified(self, job_id: uuid.UUID, token: uuid.UUID, verified_at: datetime) -> ArchiveRecord:
        row = await self._owned(job_id, token)
        row.state = "verified"
        row.verified_at = verified_at
        row.lease_token = None
        row.lease_until = None
        row.last_error = None
        row.updated_at = verified_at
        return await self._commit(row)

    async def save_failed(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        error: str,
        failed_at: datetime,
    ) -> ArchiveRecord:
        row = await self._require(job_id, for_update=True)
        if row.state in TERMINAL_ARCHIVE_STATES:
            record = _record_from_row(row)
            await self._session.rollback()
            return record
        self._assert_owner(row, token)
        row.state = "failed"
        row.last_error = error
        row.lease_token = None
        row.lease_until = None
        row.updated_at = failed_at
        return await self._commit(row)

    async def claim_purge_path(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        claimed_at: datetime,
        lease_until: datetime,
    ) -> ArchiveClaim:
        safe_path = _validate_relative_path(relative_path)
        row = await self._require(job_id, for_update=True)
        record = _record_from_row(row)
        if record.state != "verified" or safe_path in record.purged_paths:
            await self._session.rollback()
            return ArchiveClaim(False, record)
        if _lease_active(record, claimed_at):
            await self._session.rollback()
            return ArchiveClaim(False, record)
        if record.purge_pending_path is not None and record.purge_pending_path != safe_path:
            await self._session.rollback()
            return ArchiveClaim(False, record)
        row.purge_pending_path = safe_path
        row.lease_token = token
        row.lease_until = lease_until
        row.updated_at = claimed_at
        return ArchiveClaim(True, await self._commit(row))

    async def complete_purge_path(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        *,
        fully_purged: bool,
        purged_at: datetime,
    ) -> ArchiveRecord:
        safe_path = _validate_relative_path(relative_path)
        row = await self._owned(job_id, token)
        if row.purge_pending_path != safe_path:
            await self._session.rollback()
            raise ArchiveLeaseLost("purge intent no longer matches this artifact")
        purged_paths = list(row.purged_paths or [])
        if safe_path not in purged_paths:
            purged_paths.append(safe_path)
        row.purged_paths = purged_paths
        row.state = "purged" if fully_purged else "verified"
        row.purged_at = purged_at if fully_purged else None
        row.purge_pending_path = None
        row.lease_token = None
        row.lease_until = None
        row.updated_at = purged_at
        return await self._commit(row)

    async def invalidate_changed_artifact(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        reason: str,
        detected_at: datetime,
    ) -> ArchiveRecord:
        safe_path = _validate_relative_path(relative_path)
        row = await self._owned(job_id, token)
        if row.purge_pending_path != safe_path:
            await self._session.rollback()
            raise ArchiveLeaseLost("purge intent no longer matches this artifact")
        previous_remote = row.remote_manifest_path
        row.state = "failed"
        row.remote_manifest_path = None
        row.manifest = None
        row.uploaded_at = None
        row.verified_at = None
        row.purged_at = None
        row.purged_paths = []
        row.purge_pending_path = None
        row.lease_token = None
        row.lease_until = None
        row.last_error = f"{reason}; previous verified manifest: {previous_remote}"
        row.updated_at = detected_at
        return await self._commit(row)

    async def _find(self, job_id: uuid.UUID, *, for_update: bool = False) -> JobArchive | None:
        statement = select(JobArchive).where(JobArchive.job_id == job_id)
        if for_update:
            statement = statement.with_for_update()
        result = await self._session.execute(statement)
        return result.scalar_one_or_none()

    async def _require(self, job_id: uuid.UUID, *, for_update: bool = False) -> JobArchive:
        row = await self._find(job_id, for_update=for_update)
        if row is None:
            raise LookupError(f"job archive not found: {job_id}")
        return row

    async def _owned(self, job_id: uuid.UUID, token: uuid.UUID) -> JobArchive:
        row = await self._require(job_id, for_update=True)
        if row.state in TERMINAL_ARCHIVE_STATES and row.lease_token is None:
            await self._session.rollback()
            raise ArchiveLeaseLost("archive is already terminal")
        try:
            self._assert_owner(row, token)
        except ArchiveLeaseLost:
            await self._session.rollback()
            raise
        return row

    @staticmethod
    def _assert_owner(row: JobArchive, token: uuid.UUID) -> None:
        if row.lease_token != token:
            raise ArchiveLeaseLost("archive lease belongs to another process")

    async def _commit(self, row: JobArchive) -> ArchiveRecord:
        try:
            await self._session.commit()
        except Exception:
            await self._session.rollback()
            raise
        await self._session.refresh(row)
        return _record_from_row(row)


def _validate_artifact(artifact: ArchiveArtifact) -> ArchiveArtifact:
    return ArchiveArtifact(
        _validate_relative_path(artifact.relative_path),
        _parse_retention_class(artifact.retention_class),
    )


def _validate_relative_path(value: str) -> str:
    posix_path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if (
        not value
        or "\\" in value
        or posix_path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or any(part in {"", ".", ".."} for part in posix_path.parts)
    ):
        raise InvalidArchivePath(f"unsafe archive path: {value!r}")
    return posix_path.as_posix()


def _parse_retention_class(value: object) -> RetentionClass:
    if value not in {"final", "intermediate"}:
        raise ValueError(f"unsupported retention class: {value!r}")
    return cast(RetentionClass, value)


def _parse_archive_state(value: object) -> ArchiveState:
    if value not in {"pending", "uploaded", "verified", "purged", "failed"}:
        raise ValueError(f"unsupported archive state: {value!r}")
    return cast(ArchiveState, value)


def _retention_for(retention_class: RetentionClass) -> timedelta:
    parsed = _parse_retention_class(retention_class)
    if parsed == "final":
        return FINAL_RETENTION
    if parsed == "intermediate":
        return INTERMEDIATE_RETENTION
    raise AssertionError("retention class parser returned an impossible value")


def _validate_sha256(value: str) -> str:
    normalized = value.lower()
    if len(normalized) != 64 or any(character not in "0123456789abcdef" for character in normalized):
        raise ValueError("hash boundary returned an invalid SHA-256 digest")
    return normalized


def _serialize_manifest(manifest: ArchiveManifest) -> bytes:
    return json.dumps(
        manifest.as_dict(),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _record_from_row(row: JobArchive) -> ArchiveRecord:
    purged_paths = tuple(_validate_relative_path(str(path)) for path in (row.purged_paths or ()))
    return ArchiveRecord(
        job_id=row.job_id,
        state=_parse_archive_state(row.state),
        remote_manifest_path=(
            _validate_relative_path(row.remote_manifest_path) if row.remote_manifest_path is not None else None
        ),
        manifest=ArchiveManifest.from_dict(row.manifest) if row.manifest else None,
        attempt_count=row.attempt_count,
        uploaded_at=_optional_db_datetime(row.uploaded_at),
        verified_at=_optional_db_datetime(row.verified_at),
        purged_at=_optional_db_datetime(row.purged_at),
        purged_paths=purged_paths,
        lease_token=row.lease_token,
        lease_until=_optional_db_datetime(row.lease_until),
        purge_pending_path=(
            _validate_relative_path(row.purge_pending_path) if row.purge_pending_path is not None else None
        ),
        last_error=row.last_error,
        updated_at=_db_datetime(row.updated_at),
    )


def _lease_active(record: ArchiveRecord, now: datetime) -> bool:
    return (
        record.lease_token is not None and record.lease_until is not None and _as_utc(record.lease_until) > _as_utc(now)
    )


def _db_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _optional_db_datetime(value: datetime | None) -> datetime | None:
    return _db_datetime(value) if value is not None else None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("archive clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
