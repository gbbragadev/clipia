from __future__ import annotations

import hashlib
import io
import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, JobArchive, User
from app.services.job_archive import (
    ArchiveArtifact,
    ArchiveClaim,
    ArchiveManifest,
    ArchiveRecord,
    ArchiveService,
    ArtifactManifest,
    InvalidArchivePath,
    RemoteObject,
    SqlAlchemyJobArchiveRepository,
)

NOW = datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc)
JOB_ID = uuid.UUID("4ac7564e-5782-41c6-9085-a12ca846b0a3")


class MemoryFileSystem:
    def __init__(self, files: dict[str, bytes], events: list[str]) -> None:
        self.files = dict(files)
        self.deleted: list[str] = []
        self.events = events

    def size(self, relative_path: str) -> int:
        return len(self.files[relative_path])

    def delete(self, relative_path: str) -> None:
        self.events.append(f"delete:{relative_path}")
        self.deleted.append(relative_path)
        self.files.pop(relative_path, None)

    def exists(self, relative_path: str) -> bool:
        return relative_path in self.files


class MemoryUploader:
    def __init__(
        self,
        filesystem: MemoryFileSystem,
        *,
        fail_path: str | None = None,
        mismatch_path: str | None = None,
        missing_path: str | None = None,
    ) -> None:
        self.filesystem = filesystem
        self.fail_path = fail_path
        self.mismatch_path = mismatch_path
        self.missing_path = missing_path
        self.remote: dict[str, RemoteObject] = {}
        self.uploaded_payloads: dict[str, bytes] = {}

    def copy(self, relative_path: str, remote_path: str) -> None:
        if relative_path == self.fail_path:
            raise OSError("simulated upload failure")
        payload = self.filesystem.files[relative_path]
        digest = hashlib.sha256(payload).hexdigest()
        if relative_path == self.mismatch_path:
            digest = "0" * 64
        self.remote[remote_path] = RemoteObject(size=len(payload), sha256=digest)

    def write(self, remote_path: str, payload: bytes) -> None:
        self.uploaded_payloads[remote_path] = payload
        self.remote[remote_path] = RemoteObject(
            size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )

    def verify_file(
        self,
        relative_path: str,
        remote_path: str,
        *,
        expected_size: int,
        expected_sha256: str,
    ) -> None:
        remote = None if self.missing_path and remote_path.endswith(self.missing_path) else self.remote.get(remote_path)
        if remote is None:
            raise RuntimeError(f"missing remote object: {remote_path}")
        if remote.size != expected_size:
            raise RuntimeError(f"size mismatch for remote object: {remote_path}")
        if remote.sha256 != expected_sha256:
            raise RuntimeError(f"SHA-256 mismatch for remote object: {remote_path}")

    def verify_payload(self, remote_path: str, payload: bytes) -> None:
        remote = self.remote.get(remote_path)
        if remote is None:
            raise RuntimeError(f"missing remote object: {remote_path}")
        assert remote.size == len(payload)
        assert remote.sha256 == hashlib.sha256(payload).hexdigest()


class MemoryArchiveRepository:
    def __init__(
        self,
        events: list[str],
        *,
        fail_verified: bool = False,
        fail_purge_complete: bool = False,
    ) -> None:
        self.events = events
        self.fail_verified = fail_verified
        self.fail_purge_complete = fail_purge_complete
        self.records: dict[uuid.UUID, ArchiveRecord] = {}

    async def get(self, job_id: uuid.UUID) -> ArchiveRecord | None:
        return self.records.get(job_id)

    async def claim_archive(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        claimed_at: datetime,
        lease_until: datetime,
    ) -> ArchiveClaim:
        previous = self.records.get(job_id)
        if previous is not None and previous.state in {"verified", "purged"}:
            return ArchiveClaim(False, previous)
        if previous is not None and previous.lease_until is not None and previous.lease_until > claimed_at:
            return ArchiveClaim(False, previous)
        record = ArchiveRecord(
            job_id=job_id,
            state="pending",
            remote_manifest_path=previous.remote_manifest_path if previous else None,
            manifest=previous.manifest if previous else None,
            attempt_count=(previous.attempt_count if previous else 0) + 1,
            uploaded_at=previous.uploaded_at if previous else None,
            verified_at=previous.verified_at if previous else None,
            purged_at=previous.purged_at if previous else None,
            purged_paths=previous.purged_paths if previous else (),
            lease_token=token,
            lease_until=lease_until,
            purge_pending_path=None,
            last_error=None,
            updated_at=claimed_at,
        )
        self.records[job_id] = record
        return ArchiveClaim(True, record)

    async def save_prepared(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        remote_manifest_path: str,
        manifest: ArchiveManifest,
        prepared_at: datetime,
    ) -> ArchiveRecord:
        assert self.records[job_id].lease_token == token
        record = replace(
            self.records[job_id],
            remote_manifest_path=remote_manifest_path,
            manifest=manifest,
            updated_at=prepared_at,
        )
        self.records[job_id] = record
        return record

    async def save_uploaded(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        uploaded_at: datetime,
    ) -> ArchiveRecord:
        assert self.records[job_id].lease_token == token
        record = replace(
            self.records[job_id],
            state="uploaded",
            uploaded_at=uploaded_at,
            updated_at=uploaded_at,
        )
        self.records[job_id] = record
        return record

    async def save_verified(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        verified_at: datetime,
    ) -> ArchiveRecord:
        assert self.records[job_id].lease_token == token
        if self.fail_verified:
            self.fail_verified = False
            raise RuntimeError("simulated manifest persistence failure")
        self.events.append("persist:verified")
        record = replace(
            self.records[job_id],
            state="verified",
            verified_at=verified_at,
            lease_token=None,
            lease_until=None,
            updated_at=verified_at,
        )
        self.records[job_id] = record
        return record

    async def save_failed(
        self,
        job_id: uuid.UUID,
        token: uuid.UUID,
        error: str,
        failed_at: datetime,
    ) -> ArchiveRecord:
        if self.records[job_id].state in {"verified", "purged"}:
            return self.records[job_id]
        assert self.records[job_id].lease_token == token
        record = replace(
            self.records[job_id],
            state="failed",
            lease_token=None,
            lease_until=None,
            last_error=error,
            updated_at=failed_at,
        )
        self.records[job_id] = record
        return record

    async def claim_purge_path(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        claimed_at: datetime,
        lease_until: datetime,
    ) -> ArchiveClaim:
        current = self.records[job_id]
        if current.lease_until is not None and current.lease_until > claimed_at:
            return ArchiveClaim(False, current)
        self.events.append(f"persist:purge-intent:{relative_path}")
        record = replace(
            current,
            lease_token=token,
            lease_until=lease_until,
            purge_pending_path=relative_path,
            updated_at=claimed_at,
        )
        self.records[job_id] = record
        return ArchiveClaim(True, record)

    async def complete_purge_path(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        *,
        fully_purged: bool,
        purged_at: datetime,
    ) -> ArchiveRecord:
        current = self.records[job_id]
        assert current.lease_token == token
        if self.fail_purge_complete:
            self.fail_purge_complete = False
            raise RuntimeError("simulated purge completion persistence failure")
        purged_paths = tuple(dict.fromkeys((*current.purged_paths, relative_path)))
        self.events.append(f"persist:purged:{relative_path}")
        record = replace(
            current,
            state="purged" if fully_purged else "verified",
            purged_paths=purged_paths,
            purged_at=purged_at if fully_purged else None,
            lease_token=None,
            lease_until=None,
            purge_pending_path=None,
            updated_at=purged_at,
        )
        self.records[job_id] = record
        return record

    async def invalidate_changed_artifact(
        self,
        job_id: uuid.UUID,
        relative_path: str,
        token: uuid.UUID,
        reason: str,
        detected_at: datetime,
    ) -> ArchiveRecord:
        current = self.records[job_id]
        assert current.lease_token == token
        assert current.purge_pending_path == relative_path
        record = replace(
            current,
            state="failed",
            remote_manifest_path=None,
            manifest=None,
            uploaded_at=None,
            verified_at=None,
            purged_at=None,
            purged_paths=(),
            lease_token=None,
            lease_until=None,
            purge_pending_path=None,
            last_error=reason,
            updated_at=detected_at,
        )
        self.records[job_id] = record
        return record


class FrozenClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def sha256_for(filesystem: MemoryFileSystem, relative_path: str) -> str:
    return hashlib.sha256(filesystem.files[relative_path]).hexdigest()


def artifacts() -> tuple[ArchiveArtifact, ...]:
    return (
        ArchiveArtifact("jobs/4ac/final.mp4", "final"),
        ArchiveArtifact("jobs/4ac/thumbnail.jpg", "final"),
        ArchiveArtifact("jobs/4ac/metadata.json", "final"),
        ArchiveArtifact("jobs/4ac/project/timeline.json", "intermediate"),
    )


def make_service(
    *,
    fail_path: str | None = None,
    mismatch_path: str | None = None,
    missing_path: str | None = None,
    fail_verified: bool = False,
    fail_purge_complete: bool = False,
) -> tuple[ArchiveService, MemoryFileSystem, MemoryArchiveRepository, MemoryUploader, FrozenClock, list[str]]:
    events: list[str] = []
    filesystem = MemoryFileSystem(
        {
            "jobs/4ac/final.mp4": b"final-video",
            "jobs/4ac/thumbnail.jpg": b"thumbnail",
            "jobs/4ac/metadata.json": b'{"status":"complete"}',
            "jobs/4ac/project/timeline.json": b'{"clips":[]}',
        },
        events,
    )
    repository = MemoryArchiveRepository(
        events,
        fail_verified=fail_verified,
        fail_purge_complete=fail_purge_complete,
    )
    uploader = MemoryUploader(
        filesystem,
        fail_path=fail_path,
        mismatch_path=mismatch_path,
        missing_path=missing_path,
    )
    clock = FrozenClock(NOW)
    service = ArchiveService(
        repository=repository,
        filesystem=filesystem,
        uploader=uploader,
        clock=clock,
        hash_file=lambda relative_path: sha256_for(filesystem, relative_path),
        remote_root="clipia-archive",
    )
    return service, filesystem, repository, uploader, clock, events


@pytest.mark.asyncio
async def test_upload_failure_records_resumable_failure_and_preserves_every_local_file() -> None:
    service, filesystem, repository, _uploader, _clock, _events = make_service(fail_path="jobs/4ac/thumbnail.jpg")

    record = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")

    assert record.state == "failed"
    assert record.attempt_count == 1
    assert "upload failure" in (record.last_error or "")
    assert filesystem.deleted == []
    assert set(filesystem.files) == {artifact.relative_path for artifact in artifacts()}
    assert (await repository.get(JOB_ID)) == record


@pytest.mark.asyncio
async def test_remote_hash_mismatch_records_failure_and_preserves_every_local_file() -> None:
    service, filesystem, _repository, _uploader, _clock, _events = make_service(mismatch_path="jobs/4ac/final.mp4")

    record = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")

    assert record.state == "failed"
    assert "SHA-256 mismatch" in (record.last_error or "")
    assert filesystem.deleted == []


@pytest.mark.asyncio
async def test_missing_remote_object_records_failure_and_preserves_every_local_file() -> None:
    service, filesystem, _repository, _uploader, _clock, _events = make_service(missing_path="metadata.json")

    record = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")

    assert record.state == "failed"
    assert "missing remote object" in (record.last_error or "")
    assert filesystem.deleted == []


@pytest.mark.asyncio
async def test_verified_manifest_persistence_failure_preserves_every_local_file() -> None:
    service, filesystem, _repository, _uploader, _clock, _events = make_service(fail_verified=True)

    record = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")

    assert record.state == "failed"
    assert "manifest persistence failure" in (record.last_error or "")
    assert record.manifest is not None
    assert record.remote_manifest_path is not None
    assert filesystem.deleted == []


@pytest.mark.asyncio
async def test_archive_persists_safe_manifest_with_required_metadata() -> None:
    service, _filesystem, _repository, uploader, _clock, _events = make_service()

    record = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")

    assert record.state == "verified"
    assert record.remote_manifest_path == (
        "clipia-archive/4ac7564e-5782-41c6-9085-a12ca846b0a3/20260716T120000Z/manifest.json"
    )
    payload = json.loads(uploader.uploaded_payloads[record.remote_manifest_path])
    assert payload == record.manifest.as_dict()
    assert payload["job_id"] == str(JOB_ID)
    assert payload["archived_at"] == "2026-07-16T12:00:00Z"
    assert payload["application_commit"] == "abc1234"
    assert {item["relative_path"] for item in payload["artifacts"]} == {
        artifact.relative_path for artifact in artifacts()
    }
    assert all(item["size"] > 0 and len(item["sha256"]) == 64 for item in payload["artifacts"])
    serialized = json.dumps(payload)
    assert "C:\\" not in serialized
    assert ".." not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe_path",
    ["../secret.env", "jobs/../../secret.env", "/etc/passwd", r"C:\Users\secret.txt", r"\\host\share\x"],
)
async def test_archive_rejects_absolute_and_traversal_paths(unsafe_path: str) -> None:
    service, filesystem, repository, uploader, _clock, _events = make_service()

    with pytest.raises(InvalidArchivePath):
        await service.archive(
            JOB_ID,
            (ArchiveArtifact(unsafe_path, "final"),),
            application_commit="abc1234",
        )

    assert filesystem.deleted == []
    assert uploader.remote == {}
    assert await repository.get(JOB_ID) is None


@pytest.mark.asyncio
async def test_verified_intermediates_purge_after_30_days_but_finals_wait_90_days() -> None:
    service, filesystem, repository, _uploader, clock, events = make_service()
    record = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")
    assert record.state == "verified"

    clock.now = NOW + timedelta(days=29, hours=23)
    assert await service.purge_eligible(JOB_ID) == ()
    assert filesystem.deleted == []

    clock.now = NOW + timedelta(days=30)
    assert await service.purge_eligible(JOB_ID) == ("jobs/4ac/project/timeline.json",)
    assert filesystem.deleted == ["jobs/4ac/project/timeline.json"]
    partial = await repository.get(JOB_ID)
    assert partial is not None and partial.state == "verified"
    assert partial.purged_paths == ("jobs/4ac/project/timeline.json",)

    clock.now = NOW + timedelta(days=89, hours=23)
    assert await service.purge_eligible(JOB_ID) == ()

    clock.now = NOW + timedelta(days=90)
    assert await service.purge_eligible(JOB_ID) == (
        "jobs/4ac/final.mp4",
        "jobs/4ac/thumbnail.jpg",
        "jobs/4ac/metadata.json",
    )
    complete = await repository.get(JOB_ID)
    assert complete is not None and complete.state == "purged"
    assert complete.purged_at == clock.now
    assert events.index("persist:verified") < events.index("delete:jobs/4ac/project/timeline.json")


@pytest.mark.asyncio
async def test_purge_revalidates_canonical_bytes_and_requires_a_new_archive_version_when_changed() -> None:
    service, filesystem, repository, _uploader, clock, _events = make_service()
    first = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")
    filesystem.files["jobs/4ac/project/timeline.json"] = b'{"clipz":[]}'
    clock.now = NOW + timedelta(days=30)

    assert await service.purge_eligible(JOB_ID) == ()

    rearchived = await repository.get(JOB_ID)
    assert rearchived is not None
    assert rearchived.state == "verified"
    assert rearchived.remote_manifest_path != first.remote_manifest_path
    assert rearchived.attempt_count == 2
    assert filesystem.deleted == []


@pytest.mark.asyncio
async def test_unverified_archive_never_purges_local_files() -> None:
    service, filesystem, _repository, _uploader, clock, _events = make_service(mismatch_path="jobs/4ac/final.mp4")
    await service.archive(JOB_ID, artifacts(), application_commit="abc1234")
    clock.now = NOW + timedelta(days=365)

    assert await service.purge_eligible(JOB_ID) == ()
    assert filesystem.deleted == []


@pytest.mark.asyncio
async def test_sqlalchemy_repository_keeps_one_durable_archive_row_per_job(
    db_session: AsyncSession,
    verified_user: User,
) -> None:
    job = Job(
        user_id=verified_user.id,
        topic="Archive durability",
        style="educational",
        duration_target=30,
        template_id="stock_narration",
        status="completed",
    )
    db_session.add(job)
    await db_session.commit()
    job_id = job.id
    events: list[str] = []
    filesystem = MemoryFileSystem({"jobs/durable/final.mp4": b"video"}, events)
    uploader = MemoryUploader(filesystem)
    repository = SqlAlchemyJobArchiveRepository(db_session)
    service = ArchiveService(
        repository=repository,
        filesystem=filesystem,
        uploader=uploader,
        clock=FrozenClock(NOW),
        hash_file=lambda relative_path: sha256_for(filesystem, relative_path),
        remote_root="clipia-archive",
    )
    artifact = ArchiveArtifact("jobs/durable/final.mp4", "final")

    first = await service.archive(job_id, (artifact,), application_commit="abc1234")
    second = await service.archive(job_id, (artifact,), application_commit="abc1234")

    assert db_session.in_transaction() is False
    rows = (await db_session.execute(sa.select(JobArchive).where(JobArchive.job_id == job_id))).scalars().all()
    assert first.state == "verified"
    assert second.state == "verified"
    assert second.attempt_count == 1
    assert len(rows) == 1
    assert rows[0].manifest is not None
    assert rows[0].remote_manifest_path == f"clipia-archive/{job_id}/20260716T120000Z/manifest.json"


def test_job_archive_model_enforces_one_row_per_job_and_supported_states() -> None:
    table = JobArchive.__table__
    unique_columns = {
        tuple(constraint.columns.keys())
        for constraint in table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    checks = {
        constraint.name: str(constraint.sqltext)
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }

    assert ("job_id",) in unique_columns
    assert checks["ck_job_archive_state"] == ("state IN ('pending', 'uploaded', 'verified', 'purged', 'failed')")
    assert table.c.remote_manifest_path.nullable is True
    assert table.c.manifest.nullable is True
    assert table.c.attempt_count.nullable is False


def test_job_archive_migration_is_pinned_reversible_and_single_head(monkeypatch: pytest.MonkeyPatch) -> None:
    migration_path = Path("alembic/versions/20260716_0002_job_archives.py")
    spec = spec_from_file_location("job_archives", migration_path)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    assert migration.revision == "20260716_0002"
    assert migration.down_revision == "20260716_0001"
    # The archive migration remains pinned to its own predecessor; later
    # growth/always-on branches are reconciled by the explicit merge head.
    assert ScriptDirectory.from_config(Config("alembic.ini")).get_heads() == ["20260717_0001"]

    engine = sa.create_engine("sqlite:///:memory:")
    metadata = sa.MetaData()
    sa.Table("jobs", metadata, sa.Column("id", sa.Uuid(), primary_key=True))
    with engine.begin() as connection:
        metadata.create_all(connection)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()

        inspector = sa.inspect(connection)
        columns = {column["name"]: column for column in inspector.get_columns("job_archives")}
        assert {
            "id",
            "job_id",
            "state",
            "remote_manifest_path",
            "manifest",
            "attempt_count",
            "purged_paths",
            "created_at",
            "updated_at",
            "uploaded_at",
            "verified_at",
            "purged_at",
            "lease_token",
            "lease_until",
            "purge_pending_path",
            "last_error",
        } == set(columns)
        assert columns["state"]["nullable"] is False

        unique_columns = {
            tuple(constraint["column_names"]) for constraint in inspector.get_unique_constraints("job_archives")
        }
        assert ("job_id",) in unique_columns
        foreign_keys = inspector.get_foreign_keys("job_archives")
        assert foreign_keys[0]["referred_table"] == "jobs"
        assert foreign_keys[0]["options"]["ondelete"] == "CASCADE"
        checks = {check["name"] for check in inspector.get_check_constraints("job_archives")}
        assert "ck_job_archive_state" in checks

        migration.downgrade()
        assert "job_archives" not in sa.inspect(connection).get_table_names()


def test_job_archive_migration_emits_postgres_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    migration_path = Path("alembic/versions/20260716_0002_job_archives.py")
    spec = spec_from_file_location("job_archives_postgres", migration_path)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    output = io.StringIO()
    operations = Operations(
        MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    )
    monkeypatch.setattr(migration, "op", operations)

    migration.upgrade()
    migration.downgrade()

    ddl = output.getvalue()
    assert "CREATE TABLE job_archives" in ddl
    assert "UNIQUE (job_id)" in ddl
    assert "FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE" in ddl
    assert "DROP TABLE job_archives" in ddl


def test_persisted_retention_class_fails_closed_when_unknown() -> None:
    with pytest.raises(ValueError, match="retention"):
        ArtifactManifest.from_dict(
            {
                "relative_path": "jobs/4ac/final.mp4",
                "retention_class": "future-final-policy",
                "size": 11,
                "sha256": "a" * 64,
            }
        )


@pytest.mark.asyncio
async def test_verified_archive_is_terminal_and_retry_does_not_upload_or_increment_attempt() -> None:
    service, _filesystem, _repository, uploader, clock, _events = make_service()
    verified = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")
    uploaded_paths = set(uploader.remote)
    clock.now = NOW + timedelta(days=1)

    retried = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")

    assert verified.state == "verified"
    assert retried.state == "verified"
    assert retried.attempt_count == 1
    assert retried.remote_manifest_path == verified.remote_manifest_path
    assert set(uploader.remote) == uploaded_paths


@pytest.mark.asyncio
async def test_failed_archive_retry_reuses_the_exact_manifest_version() -> None:
    service, _filesystem, _repository, uploader, clock, _events = make_service(mismatch_path="jobs/4ac/final.mp4")
    failed = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")
    assert failed.state == "failed"
    assert failed.manifest is not None
    first_manifest_path = failed.remote_manifest_path
    uploader.mismatch_path = None
    clock.now = NOW + timedelta(days=1)

    retried = await service.archive(JOB_ID, artifacts(), application_commit="abc1234")

    assert retried.state == "verified"
    assert retried.remote_manifest_path == first_manifest_path
    assert retried.manifest == failed.manifest


@pytest.mark.asyncio
async def test_purge_persists_per_artifact_intent_before_deletion() -> None:
    service, _filesystem, _repository, _uploader, clock, events = make_service()
    await service.archive(JOB_ID, artifacts(), application_commit="abc1234")
    clock.now = NOW + timedelta(days=30)

    await service.purge_eligible(JOB_ID)

    intent = "persist:purge-intent:jobs/4ac/project/timeline.json"
    deletion = "delete:jobs/4ac/project/timeline.json"
    completion = "persist:purged:jobs/4ac/project/timeline.json"
    assert events.index(intent) < events.index(deletion) < events.index(completion)


@pytest.mark.asyncio
async def test_purge_retry_completes_durable_intent_after_crash_without_duplicate_delete() -> None:
    service, filesystem, repository, _uploader, clock, _events = make_service(fail_purge_complete=True)
    await service.archive(JOB_ID, artifacts(), application_commit="abc1234")
    clock.now = NOW + timedelta(days=30)

    with pytest.raises(RuntimeError, match="purge completion persistence failure"):
        await service.purge_eligible(JOB_ID)

    interrupted = await repository.get(JOB_ID)
    assert interrupted is not None
    assert interrupted.purge_pending_path == "jobs/4ac/project/timeline.json"
    assert interrupted.purged_paths == ()
    assert filesystem.deleted == ["jobs/4ac/project/timeline.json"]

    clock.now += timedelta(minutes=16)
    assert await service.purge_eligible(JOB_ID) == ()
    resumed = await repository.get(JOB_ID)
    assert resumed is not None
    assert resumed.purge_pending_path is None
    assert resumed.purged_paths == ("jobs/4ac/project/timeline.json",)
    assert filesystem.deleted == ["jobs/4ac/project/timeline.json"]


@pytest.mark.asyncio
async def test_sqlalchemy_archive_claim_serializes_publishers_without_incrementing_busy_attempt(
    test_db: dict[str, Any],
    verified_user: User,
) -> None:
    session_factory = test_db["session_factory"]
    async with session_factory() as setup:
        job = Job(
            user_id=verified_user.id,
            topic="Concurrent archive",
            style="educational",
            duration_target=30,
            status="completed",
        )
        setup.add(job)
        await setup.commit()
        job_id = job.id

    token_one = uuid.uuid4()
    token_two = uuid.uuid4()
    async with session_factory() as first_session, session_factory() as second_session:
        first_repository = SqlAlchemyJobArchiveRepository(first_session)
        second_repository = SqlAlchemyJobArchiveRepository(second_session)
        first = await first_repository.claim_archive(job_id, token_one, NOW, NOW + timedelta(hours=1))
        second = await second_repository.claim_archive(job_id, token_two, NOW, NOW + timedelta(hours=1))
        assert second_session.in_transaction() is False

    assert first.acquired is True
    assert second.acquired is False
    assert second.record.attempt_count == 1
    assert second.record.lease_token == token_one


@pytest.mark.asyncio
async def test_sqlalchemy_rejected_purge_claim_releases_row_lock_transaction(
    test_db: dict[str, Any],
    verified_user: User,
) -> None:
    session_factory = test_db["session_factory"]
    async with session_factory() as setup:
        job = Job(
            user_id=verified_user.id,
            topic="Purge claim lock",
            style="educational",
            duration_target=30,
            status="completed",
        )
        setup.add(job)
        await setup.commit()
        job_id = job.id
        setup.add(
            JobArchive(
                job_id=job_id,
                state="verified",
                verified_at=NOW,
                remote_manifest_path="archives/job/version/manifest.json",
                manifest={
                    "job_id": str(job_id),
                    "archived_at": "2026-07-16T12:00:00Z",
                    "application_commit": "abc1234",
                    "artifacts": [
                        {
                            "relative_path": "output/final.mp4",
                            "retention_class": "final",
                            "size": 5,
                            "sha256": "a" * 64,
                        }
                    ],
                },
                attempt_count=1,
            )
        )
        await setup.commit()

    async with session_factory() as first_session, session_factory() as second_session:
        first_repository = SqlAlchemyJobArchiveRepository(first_session)
        second_repository = SqlAlchemyJobArchiveRepository(second_session)
        first = await first_repository.claim_purge_path(
            job_id,
            "output/final.mp4",
            uuid.uuid4(),
            NOW,
            NOW + timedelta(minutes=15),
        )
        second = await second_repository.claim_purge_path(
            job_id,
            "output/final.mp4",
            uuid.uuid4(),
            NOW,
            NOW + timedelta(minutes=15),
        )

        assert first.acquired is True
        assert second.acquired is False
        assert second_session.in_transaction() is False
