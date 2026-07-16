from __future__ import annotations

import hashlib
import io
import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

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
    ArchiveManifest,
    ArchiveRecord,
    ArchiveService,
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

    def stat(self, remote_path: str) -> RemoteObject | None:
        if self.missing_path and remote_path.endswith(self.missing_path):
            return None
        return self.remote.get(remote_path)


class MemoryArchiveRepository:
    def __init__(self, events: list[str], *, fail_verified: bool = False) -> None:
        self.events = events
        self.fail_verified = fail_verified
        self.records: dict[uuid.UUID, ArchiveRecord] = {}

    async def get(self, job_id: uuid.UUID) -> ArchiveRecord | None:
        return self.records.get(job_id)

    async def save_pending(self, job_id: uuid.UUID, attempted_at: datetime) -> ArchiveRecord:
        previous = self.records.get(job_id)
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
            last_error=None,
            updated_at=attempted_at,
        )
        self.records[job_id] = record
        return record

    async def save_uploaded(
        self,
        job_id: uuid.UUID,
        remote_manifest_path: str,
        manifest: ArchiveManifest,
        uploaded_at: datetime,
    ) -> ArchiveRecord:
        record = replace(
            self.records[job_id],
            state="uploaded",
            remote_manifest_path=remote_manifest_path,
            manifest=manifest,
            uploaded_at=uploaded_at,
            updated_at=uploaded_at,
        )
        self.records[job_id] = record
        return record

    async def save_verified(self, job_id: uuid.UUID, verified_at: datetime) -> ArchiveRecord:
        if self.fail_verified:
            self.fail_verified = False
            raise RuntimeError("simulated manifest persistence failure")
        self.events.append("persist:verified")
        record = replace(
            self.records[job_id],
            state="verified",
            verified_at=verified_at,
            updated_at=verified_at,
        )
        self.records[job_id] = record
        return record

    async def save_failed(
        self,
        job_id: uuid.UUID,
        error: str,
        failed_at: datetime,
        *,
        remote_manifest_path: str | None = None,
        manifest: ArchiveManifest | None = None,
    ) -> ArchiveRecord:
        record = replace(
            self.records[job_id],
            state="failed",
            remote_manifest_path=remote_manifest_path or self.records[job_id].remote_manifest_path,
            manifest=manifest or self.records[job_id].manifest,
            last_error=error,
            updated_at=failed_at,
        )
        self.records[job_id] = record
        return record

    async def save_purged_paths(
        self,
        job_id: uuid.UUID,
        purged_paths: tuple[str, ...],
        *,
        fully_purged: bool,
        purged_at: datetime,
    ) -> ArchiveRecord:
        record = replace(
            self.records[job_id],
            state="purged" if fully_purged else "verified",
            purged_paths=purged_paths,
            purged_at=purged_at if fully_purged else None,
            updated_at=purged_at,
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
    repository = MemoryArchiveRepository(events, fail_verified=fail_verified)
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

    first = await service.archive(job.id, (artifact,), application_commit="abc1234")
    second = await service.archive(job.id, (artifact,), application_commit="abc1234")

    rows = (await db_session.execute(sa.select(JobArchive).where(JobArchive.job_id == job.id))).scalars().all()
    assert first.state == "verified"
    assert second.state == "verified"
    assert second.attempt_count == 2
    assert len(rows) == 1
    assert rows[0].manifest is not None
    assert rows[0].remote_manifest_path == f"clipia-archive/{job.id}/20260716T120000Z/manifest.json"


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
    assert ScriptDirectory.from_config(Config("alembic.ini")).get_heads() == ["20260716_0002"]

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
