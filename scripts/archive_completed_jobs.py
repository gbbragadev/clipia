from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.config import settings
from app.db.engine import worker_session
from app.db.models import Job
from app.services.job_archive import (
    ArchiveArtifact,
    ArchiveService,
    RcloneCryptUploader,
    RootedArchiveFileSystem,
    SqlAlchemyJobArchiveRepository,
)


def _metadata_payload(job: Job) -> bytes:
    return json.dumps(
        {
            "job_id": str(job.id),
            "status": job.status,
            "topic": job.topic,
            "style": job.style,
            "template_id": job.template_id,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "script": job.script,
            "editor_state": job.editor_state,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _discover_artifacts(
    job: Job,
    filesystem: RootedArchiveFileSystem,
) -> tuple[ArchiveArtifact, ...]:
    job_id = str(job.id)
    metadata_path = f"archive-metadata/{job_id}.json"
    if not filesystem.exists(metadata_path):
        filesystem.write_bytes(metadata_path, _metadata_payload(job))

    artifacts: list[ArchiveArtifact] = [
        ArchiveArtifact(f"output/{job_id}.mp4", "final"),
    ]
    thumbnail_path = f"output/{job_id}.jpg"
    if filesystem.exists(thumbnail_path):
        artifacts.append(ArchiveArtifact(thumbnail_path, "final"))
    artifacts.append(ArchiveArtifact(metadata_path, "final"))
    artifacts.extend(
        ArchiveArtifact(relative_path, "intermediate") for relative_path in filesystem.iter_files(f"jobs/{job_id}")
    )
    return tuple(artifacts)


async def run_completed_job_archives(
    *,
    application_commit: str,
    limit: int,
    skip_purge: bool,
) -> dict[str, object]:
    crypt_remote = os.environ.get("RCLONE_CRYPT_REMOTE", "")
    if not crypt_remote:
        raise RuntimeError("RCLONE_CRYPT_REMOTE is required")
    storage_root = Path(settings.STORAGE_DIR)
    filesystem = RootedArchiveFileSystem(storage_root)
    uploader = RcloneCryptUploader(filesystem, crypt_remote)
    outcomes: list[dict[str, object]] = []

    async with worker_session() as session:
        result = await session.execute(
            select(Job)
            .where(Job.status.in_(("completed", "editable")))
            .order_by(Job.completed_at.asc(), Job.created_at.asc())
            .limit(limit)
        )
        for job in result.scalars():
            repository = SqlAlchemyJobArchiveRepository(session)
            service = ArchiveService(
                repository=repository,
                filesystem=filesystem,
                uploader=uploader,
                clock=lambda: datetime.now(timezone.utc),
                hash_file=filesystem.sha256,
                remote_root="archives",
            )
            try:
                existing = await repository.get(job.id)
                if existing is not None and existing.state in {"verified", "purged"}:
                    record = existing
                else:
                    if existing is not None and existing.manifest is not None:
                        artifacts = tuple(
                            ArchiveArtifact(artifact.relative_path, artifact.retention_class)
                            for artifact in existing.manifest.artifacts
                        )
                    else:
                        artifacts = _discover_artifacts(job, filesystem)
                    record = await service.archive(
                        job.id,
                        artifacts,
                        application_commit=application_commit,
                    )
                purged = () if skip_purge else await service.purge_eligible(job.id)
                outcomes.append(
                    {
                        "job_id": str(job.id),
                        "state": record.state,
                        "attempt_count": record.attempt_count,
                        "purged": list(purged),
                    }
                )
            except Exception as exc:
                outcomes.append({"job_id": str(job.id), "state": "error", "error": str(exc)})

    return {
        "status": "complete" if all(item["state"] != "error" for item in outcomes) else "partial",
        "jobs": outcomes,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Archive completed Clipia jobs through rclone cryptcheck/download")
    parser.add_argument("--application-commit", required=True)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--skip-purge", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.limit < 1:
        raise SystemExit("--limit must be positive")
    result = asyncio.run(
        run_completed_job_archives(
            application_commit=args.application_commit,
            limit=args.limit,
            skip_purge=args.skip_purge,
        )
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
