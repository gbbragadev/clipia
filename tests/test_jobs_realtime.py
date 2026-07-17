"""Status em tempo real dos jobs: corrida do export e grid reativa.

Bug raiz do export: POST /render enfileirava o re-render mas NAO tocava o Redis;
entre o POST e o worker (--pool=solo, fila pode estar ocupada) o /status devolvia
o "completed" estale do pipeline original e o editor liberava o download da versao
pre-edicao.
"""

import importlib

import pytest
from sqlalchemy import select

from app.config import settings
from app.db.models import Job, JobDispatch
from app.worker import tasks as worker_tasks
from app.worker.execution_routing import notebook_fallback_routing_dependencies


@pytest.mark.asyncio
async def test_render_marks_redis_rendering_before_worker_starts(
    client,
    app,
    job_factory,
    verified_user,
    auth_headers,
    storage_dir,
    test_db,
    monkeypatch,
):
    job = await job_factory(status="completed")
    fake_redis = app.state.fake_redis
    # Estado estale do pipeline original (worker ainda nao pegou o re-render).
    fake_redis.hset(f"job:{job.id}", mapping={"status": "completed", "progress": 1.0})
    (storage_dir / "jobs" / str(job.id)).mkdir(parents=True)

    resp = await client.post(f"/api/v1/jobs/{job.id}/render", headers=auth_headers(verified_user))

    assert resp.status_code == 200
    data = fake_redis.hgetall(f"job:{job.id}")
    assert data["status"] == "rendering", (
        "POST /render deve marcar 'rendering' sincronamente; sem isso o poll do editor "
        "le 'completed' estale e libera o download da versao pre-edicao."
    )
    async with test_db["session_factory"]() as session:
        dispatch = (
            await session.execute(
                select(JobDispatch).where(JobDispatch.job_id == job.id, JobDispatch.kind == "rerender")
            )
        ).scalar_one()
        persisted_job = await session.get(Job, job.id)
        assert dispatch.state == "pending"
        assert persisted_job is not None and persisted_job.rerender_state == "debited"

    # The HTTP request only commits debit+outbox.  Exercise the background
    # publisher seam separately and prove its durable marker and broker call.
    app.state.rerender_task.apply_async.assert_not_called()
    db_engine_module = importlib.import_module("app.db.engine")
    monkeypatch.setattr(db_engine_module, "worker_session", test_db["session_factory"])
    publish = await worker_tasks._publish_job_dispatch_async(
        dispatch.id,
        routing=notebook_fallback_routing_dependencies(settings),
    )
    assert publish["outcome"] == "published"
    call = app.state.rerender_task.apply_async.call_args
    assert call.kwargs["args"][:3] == (str(job.id), str(dispatch.operation_id), str(dispatch.id))
    assert call.kwargs["args"][3] == call.kwargs["task_id"]

    async with test_db["session_factory"]() as session:
        published_dispatch = await session.get(JobDispatch, dispatch.id)
        published_job = await session.get(Job, job.id)
    assert published_dispatch is not None and published_dispatch.state == "published"
    assert published_job is not None and published_job.rerender_state == "dispatched"
    assert published_job.rerender_dispatched_at is not None

    status = await client.get(f"/api/v1/jobs/{job.id}/status", headers=auth_headers(verified_user))
    assert status.status_code == 200
    assert status.json()["status"] == "rendering"


@pytest.mark.asyncio
async def test_list_jobs_exposes_realtime_progress(client, app, job_factory, verified_user, auth_headers):
    """Grid reativa: /jobs devolve progress/current_step do Redis para o card mostrar
    a etapa atual sem F5 (antes o hash era lido e os campos descartados)."""
    job = await job_factory(status="processing")
    app.state.fake_redis.hset(
        f"job:{job.id}",
        mapping={"status": "processing", "progress": 0.45, "current_step": "transcribing"},
    )

    resp = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))

    assert resp.status_code == 200
    item = next(i for i in resp.json() if i["job_id"] == str(job.id))
    assert item["status"] == "processing"
    assert item["progress"] == pytest.approx(0.45)
    assert item["current_step"] == "transcribing"


@pytest.mark.asyncio
async def test_list_jobs_hides_download_url_while_rendering(
    client, app, job_factory, verified_user, auth_headers, storage_dir
):
    """Corrida pelo dashboard: durante o re-render o mp4 em output/ e a versao ANTIGA —
    o download some do card ate o worker terminar (achado da revisao adversarial)."""
    job = await job_factory(status="completed")
    output_dir = storage_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / f"{job.id}.mp4").write_bytes(b"video antigo")
    app.state.fake_redis.hset(f"job:{job.id}", mapping={"status": "rendering", "progress": 0.2})

    resp = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))
    item = next(i for i in resp.json() if i["job_id"] == str(job.id))
    assert item["status"] == "rendering"
    assert item["download_url"] is None, "Download ativo durante o render entrega a versao pre-edicao."

    # Render terminou -> download volta.
    app.state.fake_redis.hset(f"job:{job.id}", mapping={"status": "completed", "progress": 1.0})
    resp = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))
    item = next(i for i in resp.json() if i["job_id"] == str(job.id))
    assert item["download_url"] is not None


@pytest.mark.asyncio
async def test_list_jobs_expoe_degradacao_do_llm(client, app, job_factory, verified_user, auth_headers):
    """Q7: cascata caiu no provedor free -> card mostra 'qualidade reduzida'.
    Redis (tempo real) OU script JSONB (durabilidade pos-reboot) ligam a flag."""
    via_redis = await job_factory(status="processing")
    app.state.fake_redis.hset(f"job:{via_redis.id}", mapping={"status": "processing", "degraded": "1"})

    via_script = await job_factory(status="completed", script={"title": "t", "llm_provider": "openrouter-free"})
    normal = await job_factory(status="completed", script={"title": "t", "llm_provider": "openai"})

    resp = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))
    items = {i["job_id"]: i for i in resp.json()}

    assert items[str(via_redis.id)]["degraded"] is True
    assert items[str(via_script.id)]["degraded"] is True, "Reboot do Redis nao pode apagar o aviso (script JSONB)."
    assert items[str(normal.id)]["degraded"] is False


@pytest.mark.asyncio
async def test_list_jobs_without_redis_hash_defaults_progress(client, job_factory, verified_user, auth_headers):
    """Job antigo sem hash no Redis (expirou): progress 0 e step None, sem quebrar."""
    job = await job_factory(status="completed")

    resp = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))

    assert resp.status_code == 200
    item = next(i for i in resp.json() if i["job_id"] == str(job.id))
    assert item["progress"] == 0.0
    assert item["current_step"] is None
