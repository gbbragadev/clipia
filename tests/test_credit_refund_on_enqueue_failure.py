"""The durable dispatch outbox must compensate a debit after broker rejection.

The HTTP request no longer publishes the expensive task synchronously.  It
commits the debit and outbox together, returns an accepted response, and lets
the dispatch worker publish.  A definitive broker failure is then consumed by
the reconciler, which terminalizes the exact outbox row and refunds once.
"""

import importlib

import pytest
from sqlalchemy import select

from app.config import settings
from app.db.models import Job, JobDispatch, User
from app.worker import tasks as worker_tasks
from app.worker.execution_routing import notebook_fallback_routing_dependencies


async def _publish_with_broker_failure(test_db, dispatch_id, monkeypatch):
    db_engine_module = importlib.import_module("app.db.engine")
    monkeypatch.setattr(db_engine_module, "worker_session", test_db["session_factory"])

    def boom(*_args, **_kwargs):
        raise RuntimeError("Celery broker offline")

    monkeypatch.setattr(worker_tasks, "_send_job_dispatch_message", boom)
    return await worker_tasks._publish_job_dispatch_async(
        dispatch_id,
        routing=notebook_fallback_routing_dependencies(settings),
    )


@pytest.mark.asyncio
async def test_generate_refunds_credit_when_dispatch_fails(
    client,
    verified_user,
    auth_headers,
    monkeypatch,
    test_db,
):
    before = verified_user.credits

    response = await client.post(
        "/api/v1/generate",
        headers=auth_headers(verified_user),
        json={"topic": "um tema qualquer bem valido", "style": "educational", "duration_target": 30},
    )

    assert response.status_code == 202
    job_id = response.json()["job_id"]
    async with test_db["session_factory"]() as session:
        dispatch = (
            await session.execute(
                select(JobDispatch).where(JobDispatch.job_id == job_id, JobDispatch.kind == "generation")
            )
        ).scalar_one()
        debited_user = await session.get(User, verified_user.id)
        assert dispatch.state == "pending"
        assert debited_user is not None and debited_user.credits == before - 1

    publish = await _publish_with_broker_failure(test_db, dispatch.id, monkeypatch)
    assert publish["outcome"] == "send_failed"
    reconciled = await worker_tasks._reconcile_undispatched_job_operations_async()
    assert reconciled["dispatch_generation_refunded"] == 1

    async with test_db["session_factory"]() as session:
        fresh = await session.get(User, verified_user.id)
        job = await session.get(Job, job_id)
        terminal_dispatch = await session.get(JobDispatch, dispatch.id)
    assert fresh is not None and fresh.credits == before
    assert job is not None and job.status == "failed" and job.generation_refunded_at is not None
    assert terminal_dispatch is not None and terminal_dispatch.state == "cancelled"


@pytest.mark.asyncio
async def test_render_refunds_credit_when_enqueue_fails(
    client,
    verified_user,
    auth_headers,
    job_factory,
    monkeypatch,
    test_db,
    storage_dir,
):
    job = await job_factory(status="completed", pending_credits=1.0)
    (storage_dir / "jobs" / str(job.id)).mkdir(parents=True, exist_ok=True)
    before = verified_user.credits

    response = await client.post(f"/api/v1/jobs/{job.id}/render", headers=auth_headers(verified_user))

    assert response.status_code == 200
    async with test_db["session_factory"]() as session:
        dispatch = (
            await session.execute(
                select(JobDispatch).where(JobDispatch.job_id == job.id, JobDispatch.kind == "rerender")
            )
        ).scalar_one()
        debited_user = await session.get(User, verified_user.id)
        assert dispatch.state == "pending"
        assert debited_user is not None and debited_user.credits == before - 1

    publish = await _publish_with_broker_failure(test_db, dispatch.id, monkeypatch)
    assert publish["outcome"] == "send_failed"
    reconciled = await worker_tasks._reconcile_undispatched_job_operations_async()
    assert reconciled["dispatch_rerender_refunded"] == 1

    async with test_db["session_factory"]() as session:
        fresh = await session.get(User, verified_user.id)
        refunded_job = await session.get(Job, job.id)
        terminal_dispatch = await session.get(JobDispatch, dispatch.id)
    assert fresh is not None and fresh.credits == before
    assert refunded_job is not None
    assert refunded_job.rerender_state == "refunded"
    assert refunded_job.pending_credits == 1.0
    assert terminal_dispatch is not None and terminal_dispatch.state == "cancelled"
