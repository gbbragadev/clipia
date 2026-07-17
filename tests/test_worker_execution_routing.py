import asyncio
import importlib
import io
import json
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, JobDispatch, User
from app.services.dispatch_outbox import DispatchPayload, create_dispatch, publish_dispatch
from app.worker import tasks as worker_tasks
from app.worker.celery_app import celery_app
from app.worker.execution_routing import (
    ExecutionRoutingDependencies,
    _release_owned_routing_cycle,
    choose_execution_target,
    choose_execution_target_coalesced,
    ensure_dispatch_execution_target,
    execution_queue,
)


class HeartbeatRedis:
    def __init__(self, payload: dict[str, object] | None = None, ttl: int = -2) -> None:
        self.payload = json.dumps(payload) if payload is not None else None
        self.current_ttl = ttl

    def get(self, _key: str) -> str | None:
        return self.payload

    def ttl(self, _key: str) -> int:
        return self.current_ttl


class CoordinatedRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expirations: dict[str, int] = {}
        self.lock = threading.Lock()

    def get(self, key: str) -> str | None:
        with self.lock:
            return self.values.get(key)

    def ttl(self, key: str) -> int:
        with self.lock:
            if key not in self.values:
                return -2
            return self.expirations.get(key, -1)

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool | None:
        with self.lock:
            if nx and key in self.values:
                return None
            self.values[key] = value
            if ex is not None:
                self.expirations[key] = ex
            return True

    def delete(self, key: str) -> None:
        with self.lock:
            self.values.pop(key, None)
            self.expirations.pop(key, None)


class MonotonicClock:
    def __init__(self) -> None:
        self.current = 0.0

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


def routing_settings(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "DESKTOP_HEARTBEAT_KEY": "clipia:workers:desktop",
        "DESKTOP_HEARTBEAT_TTL_SECONDS": 90,
        "DESKTOP_WAKE_TIMEOUT_SECONDS": 180,
        "DESKTOP_HEARTBEAT_POLL_SECONDS": 30,
        "RENDER_DESKTOP_QUEUE": "render.desktop",
        "RENDER_NOTEBOOK_QUEUE": "render.notebook",
        "GIT_SHA": "candidate-revision",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def desktop_heartbeat(*, revision: str = "candidate-revision") -> dict[str, object]:
    return {
        "target": "desktop",
        "role": "render",
        "queue": "render.desktop",
        "revision": revision,
        "hostname": "render-pc",
    }


def routing_dependencies(
    redis_client: object,
    wake_sender: Callable[[], bool | None],
    wait: Callable[[float], object],
    settings: SimpleNamespace,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> ExecutionRoutingDependencies:
    return ExecutionRoutingDependencies(
        redis_client=redis_client,
        wake_sender=wake_sender,
        wait=wait,
        settings=settings,
        clock=clock,
    )


def test_fresh_desktop_heartbeat_selects_desktop_without_wake_or_wait() -> None:
    redis_client = HeartbeatRedis(desktop_heartbeat(), ttl=75)
    wake_calls: list[bool] = []
    waits: list[float] = []

    target = choose_execution_target(
        redis_client,
        lambda: wake_calls.append(True),
        waits.append,
        routing_settings(),
    )

    assert target == "desktop"
    assert wake_calls == []
    assert waits == []


def test_stale_desktop_heartbeat_sends_one_wake_and_waits_no_more_than_timeout() -> None:
    redis_client = HeartbeatRedis(desktop_heartbeat(), ttl=-1)
    wake_calls: list[bool] = []
    waits: list[float] = []
    clock = MonotonicClock()

    def wait(seconds: float) -> None:
        waits.append(seconds)
        clock.advance(seconds)

    target = choose_execution_target(
        redis_client,
        lambda: wake_calls.append(True),
        wait,
        routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=180, DESKTOP_HEARTBEAT_POLL_SECONDS=30),
        clock=clock,
    )

    assert target == "notebook"
    assert wake_calls == [True]
    assert sum(waits) == 180
    assert all(0 < seconds <= 30 for seconds in waits)


def test_wake_wait_uses_monotonic_deadline_capped_at_180_seconds() -> None:
    redis_client = HeartbeatRedis(None, ttl=-2)
    clock = MonotonicClock()
    waits: list[float] = []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        clock.advance(seconds)

    target = choose_execution_target(
        redis_client,
        lambda: None,
        wait,
        routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=181, DESKTOP_HEARTBEAT_POLL_SECONDS=30),
        clock=clock,
    )

    assert target == "notebook"
    assert sum(waits) == 180
    assert clock.current == 180


def test_blocking_waiter_cannot_hold_routing_past_the_deadline() -> None:
    redis_client = HeartbeatRedis(None, ttl=-2)
    release_waiter = threading.Event()

    def blocked_wait(_seconds: float) -> None:
        release_waiter.wait(2)

    started = time.monotonic()
    try:
        target = choose_execution_target(
            redis_client,
            lambda: None,
            blocked_wait,
            routing_settings(
                DESKTOP_WAKE_TIMEOUT_SECONDS=0.05,
                DESKTOP_HEARTBEAT_POLL_SECONDS=0.05,
            ),
        )
    finally:
        release_waiter.set()

    assert target == "notebook"
    assert time.monotonic() - started < 0.5


def test_desktop_heartbeat_that_appears_after_wake_is_selected() -> None:
    redis_client = HeartbeatRedis(None, ttl=-2)
    wake_calls: list[bool] = []
    waits: list[float] = []
    clock = MonotonicClock()

    def wait(seconds: float) -> None:
        waits.append(seconds)
        clock.advance(seconds)
        redis_client.payload = json.dumps(desktop_heartbeat())
        redis_client.current_ttl = 90

    target = choose_execution_target(
        redis_client,
        lambda: wake_calls.append(True),
        wait,
        routing_settings(),
        clock=clock,
    )

    assert target == "desktop"
    assert wake_calls == [True]
    assert waits == [30]


def test_desktop_heartbeat_from_a_different_release_falls_back_to_notebook() -> None:
    redis_client = HeartbeatRedis(desktop_heartbeat(revision="previous-revision"), ttl=75)

    target = choose_execution_target(
        redis_client,
        lambda: False,
        lambda _seconds: None,
        routing_settings(),
    )

    assert target == "notebook"


def test_offline_dispatches_reuse_one_global_wol_fallback_cycle() -> None:
    redis_client = CoordinatedRedis()
    clock = MonotonicClock()
    wakes: list[bool] = []
    waits: list[float] = []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        clock.advance(seconds)

    routing = routing_dependencies(
        redis_client,
        lambda: wakes.append(True),
        wait,
        routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=0.2, DESKTOP_HEARTBEAT_POLL_SECONDS=0.2),
        clock=clock,
    )

    assert choose_execution_target_coalesced(routing) == "notebook"
    assert choose_execution_target_coalesced(routing) == "notebook"
    assert wakes == [True]
    assert sum(waits) == pytest.approx(0.2)


def test_two_dispatch_drainers_share_the_same_inflight_wol_cycle() -> None:
    redis_client = CoordinatedRedis()
    wake_calls = 0
    wake_lock = threading.Lock()

    def wake() -> None:
        nonlocal wake_calls
        with wake_lock:
            wake_calls += 1

    routing = routing_dependencies(
        redis_client,
        wake,
        time.sleep,
        routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=0.05, DESKTOP_HEARTBEAT_POLL_SECONDS=0.05),
    )

    results: list[str] = []
    threads = [
        threading.Thread(target=lambda: results.append(choose_execution_target_coalesced(routing))) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=1)

    assert results == ["notebook", "notebook"]
    assert wake_calls == 1


def test_stale_cycle_owner_cannot_delete_a_newer_routing_lease() -> None:
    redis_client = CoordinatedRedis()
    redis_client.set("clipia:routing:cycle:revision", "new-owner", ex=30)

    _release_owned_routing_cycle(redis_client, "clipia:routing:cycle:revision", "stale-owner")

    assert redis_client.get("clipia:routing:cycle:revision") == "new-owner"


def test_execution_queue_uses_exact_target_queue_names() -> None:
    configured = routing_settings()

    assert execution_queue("desktop", configured) == "render.desktop"
    assert execution_queue("notebook", configured) == "render.notebook"


@pytest.mark.asyncio
async def test_existing_dispatch_target_bypasses_heartbeat_wake_and_debit(
    db_session: AsyncSession,
    verified_user: User,
) -> None:
    job = Job(
        user_id=verified_user.id,
        topic="Immutable route",
        style="educational",
        duration_target=30,
        template_id="stock_narration",
        credit_cost=3,
        status="queued",
    )
    db_session.add(job)
    await db_session.flush()
    dispatch = await create_dispatch(
        db_session,
        job_id=job.id,
        operation_id=job.id,
        kind="generation",
        payload=DispatchPayload(topic=job.topic),
        debited_credits=3,
        refine_debited=0,
        pending_credits_snapshot=0,
    )
    dispatch.execution_target = "desktop"
    dispatch.route_decided_at = datetime.now(timezone.utc)
    await db_session.commit()

    class ForbiddenRedis:
        def get(self, _key):
            raise AssertionError("persisted target must bypass heartbeat")

        def ttl(self, _key):
            raise AssertionError("persisted target must bypass heartbeat")

    persisted = await ensure_dispatch_execution_target(
        db_session,
        dispatch.id,
        routing=routing_dependencies(
            ForbiddenRedis(),
            lambda: (_ for _ in ()).throw(AssertionError("persisted target must bypass WoL")),
            lambda _seconds: (_ for _ in ()).throw(AssertionError("persisted target must bypass wait")),
            routing_settings(),
        ),
    )

    assert persisted.execution_target == "desktop"
    assert persisted.debited_credits == 3


@pytest.mark.asyncio
async def test_new_dispatch_persists_one_notebook_decision(
    db_session: AsyncSession,
    verified_user: User,
) -> None:
    job = Job(
        user_id=verified_user.id,
        topic="Notebook fallback",
        style="educational",
        duration_target=30,
        template_id="stock_narration",
        credit_cost=1,
        status="queued",
    )
    db_session.add(job)
    await db_session.flush()
    dispatch = await create_dispatch(
        db_session,
        job_id=job.id,
        operation_id=uuid.uuid4(),
        kind="generation",
        payload=DispatchPayload(topic=job.topic),
        debited_credits=1,
        refine_debited=0,
        pending_credits_snapshot=0,
    )
    await db_session.commit()

    persisted = await ensure_dispatch_execution_target(
        db_session,
        dispatch.id,
        routing=routing_dependencies(
            HeartbeatRedis(None, ttl=-2),
            lambda: None,
            lambda _seconds: None,
            routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=0),
        ),
    )

    assert persisted.execution_target == "notebook"
    assert persisted.route_decided_at is not None
    assert persisted.debited_credits == 1

    decided_at = persisted.route_decided_at
    reused = await ensure_dispatch_execution_target(
        db_session,
        dispatch.id,
        routing=routing_dependencies(
            SimpleNamespace(
                get=lambda _key: (_ for _ in ()).throw(AssertionError("retry must not read heartbeat")),
                ttl=lambda _key: (_ for _ in ()).throw(AssertionError("retry must not read heartbeat TTL")),
            ),
            lambda: (_ for _ in ()).throw(AssertionError("retry must not send WoL")),
            lambda _seconds: (_ for _ in ()).throw(AssertionError("retry must not wait")),
            routing_settings(),
        ),
    )
    assert reused.execution_target == "notebook"
    assert reused.route_decided_at == decided_at


def test_job_dispatch_target_constraint_accepts_only_supported_targets() -> None:
    constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in JobDispatch.__table__.constraints
        if hasattr(constraint, "sqltext")
    }

    assert constraints["ck_job_dispatch_execution_target"] == (
        "execution_target IS NULL OR execution_target IN ('desktop', 'notebook')"
    )


def test_execution_target_migration_emits_reversible_postgres_ddl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration_path = (
        Path(__file__).parents[1] / "alembic" / "versions" / "20260716_0001_job_dispatch_execution_target.py"
    )
    spec = spec_from_file_location("job_dispatch_execution_target", migration_path)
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
    assert "ADD COLUMN execution_target VARCHAR(20)" in ddl
    assert "ADD COLUMN route_decided_at TIMESTAMP WITH TIME ZONE" in ddl
    assert "ADD CONSTRAINT ck_job_dispatch_execution_target CHECK" in ddl
    assert "DROP CONSTRAINT ck_job_dispatch_execution_target" in ddl
    assert "DROP COLUMN execution_target" in ddl


@pytest.mark.asyncio
async def test_publish_persists_route_before_the_broker_callback(
    db_session: AsyncSession,
    verified_user: User,
) -> None:
    job = Job(
        user_id=verified_user.id,
        topic="Route before broker",
        style="educational",
        duration_target=30,
        template_id="stock_narration",
        credit_cost=1,
        status="queued",
    )
    db_session.add(job)
    await db_session.flush()
    dispatch = await create_dispatch(
        db_session,
        job_id=job.id,
        operation_id=job.id,
        kind="generation",
        payload=DispatchPayload(topic=job.topic),
        debited_credits=1,
        refine_debited=0,
        pending_credits_snapshot=0,
    )
    await db_session.commit()
    observed: list[tuple[str | None, datetime | None]] = []

    outcome = await publish_dispatch(
        db_session,
        dispatch.id,
        send=lambda routed, *, task_id: observed.append((routed.execution_target, routed.route_decided_at)),
        routing=routing_dependencies(
            HeartbeatRedis(desktop_heartbeat(), ttl=60),
            lambda: (_ for _ in ()).throw(AssertionError("fresh heartbeat must not wake desktop")),
            lambda _seconds: (_ for _ in ()).throw(AssertionError("fresh heartbeat must not wait")),
            routing_settings(),
        ),
    )

    assert outcome == "published"
    assert [target for target, _decided_at in observed] == ["desktop"]
    assert observed[0][1] is not None


def test_generation_pipeline_routes_every_signature_to_persisted_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = []

    class Pipeline:
        def apply_async(self):
            return None

    monkeypatch.setattr(worker_tasks, "_redis", SimpleNamespace(hset=lambda *_args, **_kwargs: None))
    monkeypatch.setattr("celery.chain", lambda *signatures: captured.extend(signatures) or Pipeline())

    worker_tasks.dispatch_pipeline(
        "job-routed",
        "Tema",
        "educational",
        45,
        execution_target="desktop",
    )

    assert len(captured) == 8
    assert [signature.options.get("queue") for signature in captured] == ["render.desktop"] * 8


def test_rerender_routes_to_persisted_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    redis_client = SimpleNamespace(delete=lambda *_args: None, hset=lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker_tasks, "_redis", redis_client)
    monkeypatch.setattr(
        worker_tasks,
        "task_rerender_video",
        SimpleNamespace(apply_async=lambda **kwargs: calls.append(kwargs)),
    )
    dispatch = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        operation_id=uuid.uuid4(),
        kind="rerender",
        payload={},
        debited_credits=1,
        execution_target="notebook",
    )

    worker_tasks._send_job_dispatch_message(dispatch, task_id=str(uuid.uuid4()))

    assert calls[0]["queue"] == "render.notebook"


def test_dispatch_work_is_isolated_from_beat_and_control_queue() -> None:
    control_tasks = {
        "cleanup_old_jobs",
        "cleanup_orphan_files",
        "drain_refine_balance_outbox",
        "reconcile_payment_checkout_dispatches",
        "reconcile_credit_ledger",
    }

    assert celery_app.conf.task_default_queue == "control"
    for task_name in control_tasks:
        assert celery_app.conf.task_routes[task_name]["queue"] == "control"
    for task_name in {"kick_job_dispatch", "reconcile_undispatched_job_operations"}:
        assert celery_app.conf.task_routes[task_name]["queue"] == "dispatch"
    assert celery_app.conf.beat_schedule["publish-beat-heartbeat"]["options"]["queue"] == "control"
    assert celery_app.conf.beat_schedule["reconcile-undispatched-job-operations"]["options"]["queue"] == "dispatch"


def test_rerender_route_has_no_unrouted_delay_fallback() -> None:
    route_source = Path("app/api/routes.py").read_text(encoding="utf-8")

    assert "task_rerender_video.delay(" not in route_source


@pytest.mark.asyncio
async def test_concurrent_publishers_share_one_transactional_route_decision(
    test_db: dict[str, Any],
    verified_user: User,
) -> None:
    async with test_db["session_factory"]() as setup:
        job = Job(
            user_id=verified_user.id,
            topic="Concurrent route",
            style="educational",
            duration_target=30,
            template_id="stock_narration",
            credit_cost=1,
            status="queued",
        )
        setup.add(job)
        await setup.flush()
        dispatch = await create_dispatch(
            setup,
            job_id=job.id,
            operation_id=job.id,
            kind="generation",
            payload=DispatchPayload(topic=job.topic),
            debited_credits=1,
            refine_debited=0,
            pending_credits_snapshot=0,
        )
        dispatch_id = dispatch.id
        await setup.commit()

    calls_lock = threading.Lock()
    first_wait_started = threading.Event()
    wake_calls = 0
    wait_calls = 0

    def wake() -> None:
        nonlocal wake_calls
        with calls_lock:
            wake_calls += 1

    def wait(seconds: float) -> None:
        nonlocal wait_calls
        with calls_lock:
            wait_calls += 1
        first_wait_started.set()
        time.sleep(seconds)

    async def publish() -> str:
        async with test_db["session_factory"]() as session:
            return await publish_dispatch(
                session,
                dispatch_id,
                send=lambda _dispatch, *, task_id: None,
                routing=routing_dependencies(
                    HeartbeatRedis(None, ttl=-2),
                    wake,
                    wait,
                    routing_settings(
                        DESKTOP_WAKE_TIMEOUT_SECONDS=0.2,
                        DESKTOP_HEARTBEAT_POLL_SECONDS=0.2,
                    ),
                ),
            )

    first = asyncio.create_task(publish())
    assert await asyncio.to_thread(first_wait_started.wait, 2)
    second = asyncio.create_task(publish())
    outcomes = await asyncio.gather(first, second)

    assert sorted(outcomes) == ["busy", "published"]
    assert wake_calls == 1
    assert wait_calls == 1


@pytest.mark.asyncio
async def test_one_offline_cycle_publishes_one_hundred_pending_dispatches_once(
    test_db: dict[str, Any],
    verified_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch_ids: list[uuid.UUID] = []
    async with test_db["session_factory"]() as setup:
        for index in range(100):
            job = Job(
                user_id=verified_user.id,
                topic=f"Burst {index}",
                style="educational",
                duration_target=30,
                template_id="stock_narration",
                credit_cost=1,
                status="queued",
            )
            setup.add(job)
            await setup.flush()
            dispatch = await create_dispatch(
                setup,
                job_id=job.id,
                operation_id=job.id,
                kind="generation",
                payload=DispatchPayload(
                    topic=job.topic,
                    style=job.style,
                    duration_target=job.duration_target,
                ),
                debited_credits=1,
                refine_debited=0,
                pending_credits_snapshot=0,
            )
            dispatch_ids.append(dispatch.id)
        await setup.commit()

    db_engine_module = importlib.import_module("app.db.engine")
    monkeypatch.setattr(db_engine_module, "worker_session", test_db["session_factory"])
    sent: list[uuid.UUID] = []
    monkeypatch.setattr(
        worker_tasks,
        "_send_job_dispatch_message",
        lambda dispatch, *, task_id: sent.append(dispatch.id),
    )
    redis_client = CoordinatedRedis()
    clock = MonotonicClock()
    wakes: list[bool] = []

    def wait(seconds: float) -> None:
        clock.advance(seconds)

    result = await worker_tasks._publish_pending_job_dispatches_async(
        dispatch_ids[0],
        routing=routing_dependencies(
            redis_client,
            lambda: wakes.append(True),
            wait,
            routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=0.2, DESKTOP_HEARTBEAT_POLL_SECONDS=0.2),
            clock=clock,
        ),
    )

    async with test_db["session_factory"]() as verification:
        persisted = (
            (await verification.execute(select(JobDispatch).where(JobDispatch.id.in_(dispatch_ids)))).scalars().all()
        )
    assert result == {
        "dispatch_id": str(dispatch_ids[0]),
        "outcome": "published",
        "published": 100,
        "next_dispatch_id": None,
    }
    assert wakes == [True]
    assert len(sent) == len(set(sent)) == 100
    assert all(row.state == "published" for row in persisted)
    assert all(row.execution_target == "notebook" and row.route_decided_at is not None for row in persisted)
    assert all(row.attempt_count == 1 and row.debited_credits == 1 for row in persisted)


@pytest.mark.asyncio
async def test_dispatch_created_during_wol_wait_joins_the_inflight_drain(
    test_db: dict[str, Any],
    verified_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def create_one(topic: str) -> uuid.UUID:
        async with test_db["session_factory"]() as session:
            job = Job(
                user_id=verified_user.id,
                topic=topic,
                style="educational",
                duration_target=30,
                template_id="stock_narration",
                credit_cost=1,
                status="queued",
            )
            session.add(job)
            await session.flush()
            dispatch = await create_dispatch(
                session,
                job_id=job.id,
                operation_id=job.id,
                kind="generation",
                payload=DispatchPayload(topic=topic, style="educational", duration_target=30),
                debited_credits=1,
                refine_debited=0,
                pending_credits_snapshot=0,
            )
            await session.commit()
            return dispatch.id

    first_id = await create_one("Before wake")
    db_engine_module = importlib.import_module("app.db.engine")
    monkeypatch.setattr(db_engine_module, "worker_session", test_db["session_factory"])
    sent: list[uuid.UUID] = []
    monkeypatch.setattr(
        worker_tasks,
        "_send_job_dispatch_message",
        lambda dispatch, *, task_id: sent.append(dispatch.id),
    )
    wait_started = threading.Event()

    def wait(seconds: float) -> None:
        wait_started.set()
        time.sleep(seconds)

    routing = routing_dependencies(
        CoordinatedRedis(),
        lambda: None,
        wait,
        routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=0.1, DESKTOP_HEARTBEAT_POLL_SECONDS=0.1),
    )
    draining = asyncio.create_task(worker_tasks._publish_pending_job_dispatches_async(first_id, routing=routing))
    assert await asyncio.to_thread(wait_started.wait, 1)
    second_id = await create_one("During wake")
    result = await draining

    assert result["published"] == 2
    assert set(sent) == {first_id, second_id}


@pytest.mark.asyncio
async def test_dispatch_created_after_drain_reuses_cooldown_without_second_wol(
    test_db: dict[str, Any],
    verified_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def create_one(topic: str) -> uuid.UUID:
        async with test_db["session_factory"]() as session:
            job = Job(
                user_id=verified_user.id,
                topic=topic,
                style="educational",
                duration_target=30,
                template_id="stock_narration",
                credit_cost=1,
                status="queued",
            )
            session.add(job)
            await session.flush()
            dispatch = await create_dispatch(
                session,
                job_id=job.id,
                operation_id=job.id,
                kind="generation",
                payload=DispatchPayload(topic=topic, style="educational", duration_target=30),
                debited_credits=1,
                refine_debited=0,
                pending_credits_snapshot=0,
            )
            await session.commit()
            return dispatch.id

    db_engine_module = importlib.import_module("app.db.engine")
    monkeypatch.setattr(db_engine_module, "worker_session", test_db["session_factory"])
    monkeypatch.setattr(worker_tasks, "_send_job_dispatch_message", lambda *_args, **_kwargs: None)
    redis_client = CoordinatedRedis()
    clock = MonotonicClock()
    wakes: list[bool] = []

    def wait(seconds: float) -> None:
        clock.advance(seconds)

    routing = routing_dependencies(
        redis_client,
        lambda: wakes.append(True),
        wait,
        routing_settings(DESKTOP_WAKE_TIMEOUT_SECONDS=0.1, DESKTOP_HEARTBEAT_POLL_SECONDS=0.1),
        clock=clock,
    )
    first_id = await create_one("First window")
    assert (await worker_tasks._publish_pending_job_dispatches_async(first_id, routing=routing))["published"] == 1
    second_id = await create_one("Second window")
    assert (await worker_tasks._publish_pending_job_dispatches_async(second_id, routing=routing))["published"] == 1
    assert wakes == [True]
