from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import JobArchive

ArchiveState = Literal["pending", "uploaded", "verified", "purged", "failed"]
RetentionClass = Literal["final", "intermediate"]

FINAL_RETENTION = timedelta(days=90)
INTERMEDIATE_RETENTION = timedelta(days=30)


class InvalidArchivePath(ValueError):
    """Raised before side effects when a manifest path is unsafe."""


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
        return cls(
            relative_path=str(payload["relative_path"]),
            retention_class=str(payload["retention_class"]),  # type: ignore[arg-type]
            size=int(payload["size"]),  # type: ignore[arg-type]
            sha256=str(payload["sha256"]),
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
        if not isinstance(artifacts, list):
            raise ValueError("archive manifest artifacts must be a list")
        archived_at = datetime.fromisoformat(str(payload["archived_at"]).replace("Z", "+00:00"))
        return cls(
            job_id=uuid.UUID(str(payload["job_id"])),
            archived_at=archived_at,
            application_commit=str(payload["application_commit"]),
            artifacts=tuple(ArtifactManifest.from_dict(item) for item in artifacts if isinstance(item, dict)),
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
    last_error: str | None
    updated_at: datetime


@dataclass(frozen=True)
class RemoteObject:
    size: int
    sha256: str


class ArchiveFileSystem(Protocol):
    def size(self, relative_path: str) -> int: ...

    def exists(self, relative_path: str) -> bool: ...

    def delete(self, relative_path: str) -> None: ...


class ArchiveUploader(Protocol):
    def copy(self, relative_path: str, remote_path: str) -> None: ...

    def write(self, remote_path: str, payload: bytes) -> None: ...

    def stat(self, remote_path: str) -> RemoteObject | None: ...


class ArchiveRepository(Protocol):
    async def get(self, job_id: uuid.UUID) -> ArchiveRecord | None: ...

    async def save_pending(self, job_id: uuid.UUID, attempted_at: datetime) -> ArchiveRecord: ...

    async def save_uploaded(
        self,
        job_id: uuid.UUID,
        remote_manifest_path: str,
        manifest: ArchiveManifest,
        uploaded_at: datetime,
    ) -> ArchiveRecord: ...

    async def save_verified(self, job_id: uuid.UUID, verified_at: datetime) -> ArchiveRecord: ...

    async def save_failed(
        self,
        job_id: uuid.UUID,
        error: str,
        failed_at: datetime,
        *,
        remote_manifest_path: str | None = None,
        manifest: ArchiveManifest | None = None,
    ) -> ArchiveRecord: ...

    async def save_purged_paths(
        self,
        job_id: uuid.UUID,
        purged_paths: tuple[str, ...],
        *,
        fully_purged: bool,
        purged_at: datetime,
    ) -> ArchiveRecord: ...


class ArchiveService:
    """Archives and purges job artifacts without coupling tests to external systems."""

    def __init__(
        self,
        *,
        repository: ArchiveRepository,
        filesystem: ArchiveFileSystem,
        uploader: ArchiveUploader,
        clock: Callable[[], datetime],
        hash_file: Callable[[str], str],
        remote_root: str,
    ) -> None:
        self._repository = repository
        self._filesystem = filesystem
        self._uploader = uploader
        self._clock = clock
        self._hash_file = hash_file
        self._remote_root = remote_root.strip("/")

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
        archived_at = _as_utc(self._clock())
        await self._repository.save_pending(job_id, archived_at)

        manifest: ArchiveManifest | None = None
        remote_manifest_path: str | None = None
        try:
            manifest = ArchiveManifest(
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
                    for artifact in safe_artifacts
                ),
            )
            version_root = self._version_root(manifest)
            for artifact in manifest.artifacts:
                self._uploader.copy(
                    artifact.relative_path,
                    f"{version_root}/artifacts/{artifact.relative_path}",
                )

            remote_manifest_path = f"{version_root}/manifest.json"
            manifest_payload = _serialize_manifest(manifest)
            self._uploader.write(remote_manifest_path, manifest_payload)
            await self._repository.save_uploaded(
                job_id,
                remote_manifest_path,
                manifest,
                archived_at,
            )

            self._verify_remote_manifest(version_root, manifest, remote_manifest_path, manifest_payload)
            return await self._repository.save_verified(job_id, _as_utc(self._clock()))
        except Exception as exc:
            return await self._repository.save_failed(
                job_id,
                str(exc),
                _as_utc(self._clock()),
                remote_manifest_path=remote_manifest_path,
                manifest=manifest,
            )

    async def purge_eligible(self, job_id: uuid.UUID) -> tuple[str, ...]:
        record = await self._repository.get(job_id)
        if record is None or record.state != "verified" or record.manifest is None or record.verified_at is None:
            return ()

        now = _as_utc(self._clock())
        age = now - _as_utc(record.verified_at)
        already_purged = set(record.purged_paths)
        retention_eligible = tuple(
            artifact.relative_path
            for artifact in record.manifest.artifacts
            if artifact.relative_path not in already_purged and age >= _retention_for(artifact.retention_class)
        )
        if not retention_eligible:
            return ()

        deleted = tuple(path for path in retention_eligible if self._filesystem.exists(path))
        for relative_path in deleted:
            self._filesystem.delete(relative_path)

        all_paths = tuple(artifact.relative_path for artifact in record.manifest.artifacts)
        updated_purged = tuple(path for path in all_paths if path in already_purged or path in retention_eligible)
        await self._repository.save_purged_paths(
            job_id,
            updated_purged,
            fully_purged=len(updated_purged) == len(all_paths),
            purged_at=now,
        )
        return deleted

    def _version_root(self, manifest: ArchiveManifest) -> str:
        timestamp = manifest.archived_at.strftime("%Y%m%dT%H%M%SZ")
        return f"{self._remote_root}/{manifest.job_id}/{timestamp}"

    def _verify_remote_manifest(
        self,
        version_root: str,
        manifest: ArchiveManifest,
        remote_manifest_path: str,
        manifest_payload: bytes,
    ) -> None:
        import hashlib

        expected = [
            (
                f"{version_root}/artifacts/{artifact.relative_path}",
                artifact.size,
                artifact.sha256,
            )
            for artifact in manifest.artifacts
        ]
        expected.append(
            (
                remote_manifest_path,
                len(manifest_payload),
                hashlib.sha256(manifest_payload).hexdigest(),
            )
        )
        for remote_path, expected_size, expected_hash in expected:
            remote = self._uploader.stat(remote_path)
            if remote is None:
                raise RuntimeError(f"missing remote object: {remote_path}")
            if remote.size != expected_size:
                raise RuntimeError(f"size mismatch for remote object: {remote_path}")
            if remote.sha256.lower() != expected_hash.lower():
                raise RuntimeError(f"SHA-256 mismatch for remote object: {remote_path}")


class SqlAlchemyJobArchiveRepository:
    """Async SQLAlchemy adapter that durably commits every external-side-effect transition."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, job_id: uuid.UUID) -> ArchiveRecord | None:
        row = await self._find(job_id)
        return _record_from_row(row) if row is not None else None

    async def save_pending(self, job_id: uuid.UUID, attempted_at: datetime) -> ArchiveRecord:
        row = await self._find(job_id)
        if row is None:
            row = JobArchive(job_id=job_id)
            self._session.add(row)
        row.state = "pending"
        row.attempt_count = (row.attempt_count or 0) + 1
        row.last_error = None
        row.updated_at = attempted_at
        return await self._commit(row)

    async def save_uploaded(
        self,
        job_id: uuid.UUID,
        remote_manifest_path: str,
        manifest: ArchiveManifest,
        uploaded_at: datetime,
    ) -> ArchiveRecord:
        row = await self._require(job_id)
        row.state = "uploaded"
        row.remote_manifest_path = remote_manifest_path
        row.manifest = manifest.as_dict()
        row.uploaded_at = uploaded_at
        row.updated_at = uploaded_at
        return await self._commit(row)

    async def save_verified(self, job_id: uuid.UUID, verified_at: datetime) -> ArchiveRecord:
        row = await self._require(job_id)
        row.state = "verified"
        row.verified_at = verified_at
        row.last_error = None
        row.updated_at = verified_at
        return await self._commit(row)

    async def save_failed(
        self,
        job_id: uuid.UUID,
        error: str,
        failed_at: datetime,
        *,
        remote_manifest_path: str | None = None,
        manifest: ArchiveManifest | None = None,
    ) -> ArchiveRecord:
        row = await self._require(job_id)
        row.state = "failed"
        row.last_error = error
        row.updated_at = failed_at
        if remote_manifest_path is not None:
            row.remote_manifest_path = remote_manifest_path
        if manifest is not None:
            row.manifest = manifest.as_dict()
        return await self._commit(row)

    async def save_purged_paths(
        self,
        job_id: uuid.UUID,
        purged_paths: tuple[str, ...],
        *,
        fully_purged: bool,
        purged_at: datetime,
    ) -> ArchiveRecord:
        row = await self._require(job_id)
        row.state = "purged" if fully_purged else "verified"
        row.purged_paths = list(purged_paths)
        row.purged_at = purged_at if fully_purged else None
        row.updated_at = purged_at
        return await self._commit(row)

    async def _find(self, job_id: uuid.UUID) -> JobArchive | None:
        result = await self._session.execute(select(JobArchive).where(JobArchive.job_id == job_id))
        return result.scalar_one_or_none()

    async def _require(self, job_id: uuid.UUID) -> JobArchive:
        row = await self._find(job_id)
        if row is None:
            raise LookupError(f"job archive not found: {job_id}")
        return row

    async def _commit(self, row: JobArchive) -> ArchiveRecord:
        try:
            await self._session.commit()
        except Exception:
            await self._session.rollback()
            raise
        await self._session.refresh(row)
        return _record_from_row(row)


def _validate_artifact(artifact: ArchiveArtifact) -> ArchiveArtifact:
    value = artifact.relative_path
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
    if artifact.retention_class not in {"final", "intermediate"}:
        raise ValueError(f"unsupported retention class: {artifact.retention_class}")
    return ArchiveArtifact(posix_path.as_posix(), artifact.retention_class)


def _retention_for(retention_class: RetentionClass) -> timedelta:
    return FINAL_RETENTION if retention_class == "final" else INTERMEDIATE_RETENTION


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
    return ArchiveRecord(
        job_id=row.job_id,
        state=row.state,  # type: ignore[arg-type]
        remote_manifest_path=row.remote_manifest_path,
        manifest=ArchiveManifest.from_dict(row.manifest) if row.manifest else None,
        attempt_count=row.attempt_count,
        uploaded_at=row.uploaded_at,
        verified_at=row.verified_at,
        purged_at=row.purged_at,
        purged_paths=tuple(row.purged_paths or ()),
        last_error=row.last_error,
        updated_at=row.updated_at,
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("archive clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")
