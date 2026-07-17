from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.api import routes as api_routes
from app.config import settings
from app.db.models import Job, User
from app.models import GenerateRequest
from tests.voice_test_support import DummyRequest, create_test_env, run


def _disk_usage(*, free: int) -> SimpleNamespace:
    return SimpleNamespace(total=free * 2, used=free, free=free)


def test_storage_admission_requires_reserve_plus_per_job_headroom(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "STORAGE_DIR", tmp_path)
    monkeypatch.setattr(settings, "DISK_RESERVE_BYTES", 1_000)
    monkeypatch.setattr(settings, "JOB_DISK_HEADROOM_BYTES", 200)

    monkeypatch.setattr(api_routes.shutil, "disk_usage", lambda _path: _disk_usage(free=1_199))
    with pytest.raises(HTTPException) as exc:
        api_routes._ensure_storage_ready()
    assert exc.value.status_code == 503

    monkeypatch.setattr(api_routes.shutil, "disk_usage", lambda _path: _disk_usage(free=1_200))
    api_routes._ensure_storage_ready()


def test_generation_rejects_low_disk_before_credit_debit_or_job_creation(tmp_path, monkeypatch) -> None:
    env = create_test_env(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "DISK_RESERVE_BYTES", 1_000)
    monkeypatch.setattr(settings, "JOB_DISK_HEADROOM_BYTES", 200)
    monkeypatch.setattr(api_routes.shutil, "disk_usage", lambda _path: _disk_usage(free=1_199))
    dispatch_kick = Mock()
    monkeypatch.setattr(api_routes.kick_job_dispatch, "apply_async", dispatch_kick)

    async def _case() -> tuple[int, int, int]:
        async with env.session_factory() as db:
            credits_before = int(await db.scalar(select(User.credits).where(User.id == env.verified_user.id)))
            with pytest.raises(HTTPException) as exc:
                await api_routes.generate.__wrapped__(
                    request=DummyRequest(),
                    req=GenerateRequest(
                        topic="Tema valido bloqueado antes do debito por falta de espaco",
                        style="educational",
                        duration_target=45,
                        voice_provider="edge",
                    ),
                    user=env.verified_user,
                    db=db,
                )
            assert exc.value.status_code == 503
            credits_after = int(await db.scalar(select(User.credits).where(User.id == env.verified_user.id)))
            job_count = int(await db.scalar(select(func.count(Job.id))) or 0)
            return credits_before, credits_after, job_count

    credits_before, credits_after, job_count = run(_case())
    assert credits_after == credits_before
    assert job_count == 0
    dispatch_kick.assert_not_called()
