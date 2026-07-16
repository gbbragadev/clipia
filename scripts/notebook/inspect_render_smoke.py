from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.db.engine import async_session, engine  # noqa: E402
from app.db.models import Job, JobDispatch  # noqa: E402


async def inspect(job_id: uuid.UUID) -> dict[str, object]:
    async with async_session() as session:
        row = (
            await session.execute(
                select(Job, JobDispatch)
                .join(JobDispatch, JobDispatch.job_id == Job.id)
                .where(Job.id == job_id, JobDispatch.kind == "generation")
            )
        ).one_or_none()
        if row is None:
            raise SystemExit("dispatch not found")
        job, dispatch = row
        return {
            "job_id": str(job.id),
            "job_status": job.status,
            "credit_cost": job.credit_cost,
            "dispatch_id": str(dispatch.id),
            "dispatch_state": dispatch.state,
            "attempt_count": dispatch.attempt_count,
            "execution_target": dispatch.execution_target,
            "route_decided_at": dispatch.route_decided_at.isoformat() if dispatch.route_decided_at else None,
        }


async def async_main() -> None:
    parser = argparse.ArgumentParser(description="Read safe routing evidence for one render smoke job.")
    parser.add_argument("job_id", type=uuid.UUID)
    args = parser.parse_args()
    try:
        print(json.dumps(await inspect(args.job_id), separators=(",", ":")))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(async_main())
