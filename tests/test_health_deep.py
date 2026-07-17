import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import observability
from app.config import settings


@pytest.fixture(autouse=True)
def reset_health_cache():
    observability._HEALTH_CACHE["expires_at"] = 0.0
    observability._HEALTH_CACHE["payload"] = None
    observability._HEALTH_CACHE["in_flight"] = None


def test_storage_probe_uses_the_same_reserve_as_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_DIR", tmp_path)
    monkeypatch.setattr(settings, "DISK_RESERVE_BYTES", 1_000)
    monkeypatch.setattr(settings, "JOB_DISK_HEADROOM_BYTES", 200)
    monkeypatch.setattr(observability.os, "access", lambda *_args: True)
    monkeypatch.setattr(
        observability.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=2_000, used=801, free=1_199),
    )

    down = observability._storage_check()
    assert down == {"status": "down", "writable": True, "free_gb": 0.0, "required_free_gb": 0.0}

    monkeypatch.setattr(
        observability.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=2_000, used=800, free=1_200),
    )
    assert observability._storage_check()["status"] == "up"


@pytest.mark.asyncio
async def test_runtime_health_session_disposes_temporary_engine_when_probe_fails(monkeypatch):
    engine = SimpleNamespace(dispose=AsyncMock())

    class SessionContext:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(observability, "build_engine", lambda _url: engine)
    monkeypatch.setattr(observability, "async_sessionmaker", lambda *_args, **_kwargs: SessionContext)

    with pytest.raises(RuntimeError, match="probe failed"):
        async with observability._runtime_session():
            raise RuntimeError("probe failed")

    engine.dispose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_storage_probe_sanitizes_disk_errors(monkeypatch):
    monkeypatch.setattr(
        observability.shutil, "disk_usage", lambda _path: (_ for _ in ()).throw(OSError("disk offline"))
    )

    result = await observability._check_storage()

    assert result["status"] == "down"
    assert result["writable"] is False
    assert "error" not in result


@pytest.mark.asyncio
async def test_health_deep_reports_healthy(client, monkeypatch):
    async def _database():
        return {"status": "up", "latency_ms": 1.2}

    async def _redis():
        return {"status": "up", "latency_ms": 0.9}

    async def _storage():
        return {"status": "up", "writable": True, "free_gb": 12.5}

    async def _celery():
        return {"status": "up", "workers": 1}

    monkeypatch.setattr(observability, "_check_database", _database)
    monkeypatch.setattr(observability, "_check_redis", _redis)
    monkeypatch.setattr(observability, "_check_storage", _storage)
    monkeypatch.setattr(observability, "_check_celery", _celery)

    response = await client.get("/health/deep")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["checks"]["database"]["status"] == "up"
    assert body["checks"]["redis"]["status"] == "up"
    assert body["checks"]["storage"]["writable"] is True
    assert body["checks"]["celery"]["workers"] == 1
    assert body["version"] == "0.1.0"


@pytest.mark.asyncio
async def test_health_deep_reports_degraded_when_only_celery_is_down(client, monkeypatch):
    monkeypatch.setattr(observability, "_check_database", lambda: _async_result({"status": "up", "latency_ms": 1.1}))
    monkeypatch.setattr(observability, "_check_redis", lambda: _async_result({"status": "up", "latency_ms": 0.8}))
    monkeypatch.setattr(
        observability, "_check_storage", lambda: _async_result({"status": "up", "writable": True, "free_gb": 8.0})
    )
    monkeypatch.setattr(observability, "_check_celery", lambda: _async_result({"status": "down", "workers": 0}))

    response = await client.get("/health/deep")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"


@pytest.mark.asyncio
async def test_health_deep_reports_unhealthy_when_database_is_down(client, monkeypatch):
    monkeypatch.setattr(
        observability, "_check_database", lambda: _async_result({"status": "down", "latency_ms": 3000.0})
    )
    monkeypatch.setattr(observability, "_check_redis", lambda: _async_result({"status": "up", "latency_ms": 0.7}))
    monkeypatch.setattr(
        observability, "_check_storage", lambda: _async_result({"status": "up", "writable": True, "free_gb": 8.0})
    )
    monkeypatch.setattr(observability, "_check_celery", lambda: _async_result({"status": "up", "workers": 1}))

    response = await client.get("/health/deep")

    assert response.status_code == 200
    assert response.json()["status"] == "unhealthy"


@pytest.mark.asyncio
async def test_health_deep_reports_unhealthy_when_storage_is_down(client, monkeypatch):
    monkeypatch.setattr(observability, "_check_database", lambda: _async_result({"status": "up"}))
    monkeypatch.setattr(observability, "_check_redis", lambda: _async_result({"status": "up"}))
    monkeypatch.setattr(
        observability,
        "_check_storage",
        lambda: _async_result({"status": "down", "writable": False, "free_gb": 8.0}),
    )
    monkeypatch.setattr(observability, "_check_celery", lambda: _async_result({"status": "up", "workers": 2}))

    response = await client.get("/health/deep")

    assert response.status_code == 200
    assert response.json()["status"] == "unhealthy"


@pytest.mark.asyncio
async def test_health_deep_caches_results_for_ten_seconds(client, monkeypatch):
    calls = {"count": 0}

    async def _database():
        calls["count"] += 1
        return {"status": "up", "latency_ms": 1.0}

    monkeypatch.setattr(observability, "_check_database", _database)
    monkeypatch.setattr(observability, "_check_redis", lambda: _async_result({"status": "up", "latency_ms": 0.7}))
    monkeypatch.setattr(
        observability, "_check_storage", lambda: _async_result({"status": "up", "writable": True, "free_gb": 8.0})
    )
    monkeypatch.setattr(observability, "_check_celery", lambda: _async_result({"status": "up", "workers": 1}))

    first = await client.get("/health/deep")
    second = await client.get("/health/deep")

    assert first.status_code == 200
    assert second.status_code == 200
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_health_deep_coalesces_concurrent_uncached_requests(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = {"count": 0}

    async def compute(version: str):
        calls["count"] += 1
        started.set()
        await release.wait()
        return {"status": "healthy", "version": version}

    monkeypatch.setattr(observability, "_compute_deep_health", compute)

    first = asyncio.create_task(observability.get_deep_health("1.2.3"))
    await started.wait()
    second = asyncio.create_task(observability.get_deep_health("1.2.3"))
    await asyncio.sleep(0)
    release.set()

    first_result, second_result = await asyncio.gather(first, second)
    assert first_result == second_result
    assert calls["count"] == 1


class FakeHeartbeatRedis:
    def __init__(self, values: dict[str, tuple[str, int]]) -> None:
        self.values = values

    def get(self, key: str):
        value = self.values.get(key)
        return value[0] if value else None

    def ttl(self, key: str) -> int:
        value = self.values.get(key)
        return value[1] if value else -2


def _heartbeat(
    *,
    target: str,
    role: str,
    queue: str,
    hostname: str = "private-host",
    pid: int = 4242,
    revision: str | None = None,
) -> str:
    return json.dumps(
        {
            "target": target,
            "role": role,
            "queue": queue,
            "hostname": hostname,
            "pid": pid,
            "device": "cpu",
            "revision": revision or observability.settings.GIT_SHA,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )


@pytest.mark.asyncio
async def test_worker_health_requires_control_and_notebook_but_not_desktop(monkeypatch):
    redis_client = FakeHeartbeatRedis(
        {
            "clipia:workers:control": (
                _heartbeat(target="notebook", role="control", queue="control"),
                25,
            ),
            "clipia:workers:dispatch": (
                _heartbeat(target="notebook", role="dispatch", queue="dispatch"),
                25,
            ),
            "clipia:workers:notebook": (
                _heartbeat(target="notebook", role="render", queue="render.notebook"),
                24,
            ),
            "clipia:scheduler:beat": (
                _heartbeat(target="notebook", role="scheduler", queue="control"),
                55,
            ),
        }
    )
    monkeypatch.setattr(observability, "get_redis", lambda: redis_client)

    result = await observability._check_celery()

    assert result == {
        "status": "up",
        "workers": 3,
        "required": {"control": "up", "dispatch": "up", "render.notebook": "up", "beat": "up"},
        "optional": {"render.desktop": "down"},
    }


@pytest.mark.asyncio
async def test_worker_health_rejects_wrong_role_queue_and_target(monkeypatch):
    redis_client = FakeHeartbeatRedis(
        {
            "clipia:workers:control": (
                _heartbeat(target="notebook", role="render", queue="control"),
                25,
            ),
            "clipia:workers:dispatch": (
                _heartbeat(target="notebook", role="control", queue="dispatch"),
                25,
            ),
            "clipia:workers:notebook": (
                _heartbeat(target="desktop", role="render", queue="render.desktop"),
                24,
            ),
            "clipia:workers:desktop": (
                _heartbeat(target="desktop", role="render", queue="render.desktop"),
                80,
            ),
        }
    )
    monkeypatch.setattr(observability, "get_redis", lambda: redis_client)

    result = await observability._check_celery()

    assert result["status"] == "down"
    assert result["workers"] == 1
    assert result["required"] == {
        "control": "down",
        "dispatch": "down",
        "render.notebook": "down",
        "beat": "down",
    }
    assert result["optional"] == {"render.desktop": "up"}


@pytest.mark.asyncio
async def test_worker_health_rejects_heartbeats_from_the_previous_release(monkeypatch):
    redis_client = FakeHeartbeatRedis(
        {
            "clipia:workers:control": (
                _heartbeat(target="notebook", role="control", queue="control", revision="previous"),
                25,
            ),
            "clipia:workers:dispatch": (
                _heartbeat(target="notebook", role="dispatch", queue="dispatch", revision="previous"),
                25,
            ),
            "clipia:workers:notebook": (
                _heartbeat(target="notebook", role="render", queue="render.notebook", revision="previous"),
                24,
            ),
            "clipia:scheduler:beat": (
                _heartbeat(target="notebook", role="scheduler", queue="control", revision="previous"),
                55,
            ),
        }
    )
    monkeypatch.setattr(observability, "get_redis", lambda: redis_client)

    result = await observability._check_celery()

    assert result["status"] == "down"
    assert result["workers"] == 0
    assert result["required"] == {
        "control": "down",
        "dispatch": "down",
        "render.notebook": "down",
        "beat": "down",
    }


@pytest.mark.asyncio
async def test_worker_health_is_unknown_when_broker_cannot_be_read(monkeypatch):
    def unavailable():
        raise ConnectionError("redis://secret-host:6382/raw-private-error")

    monkeypatch.setattr(observability, "get_redis", unavailable)

    result = await observability._check_celery()

    assert result["status"] == "unknown"
    assert result["workers"] == 0
    assert set(result["required"].values()) == {"unknown"}
    assert "secret-host" not in json.dumps(result)
    assert "raw-private-error" not in json.dumps(result)


@pytest.mark.asyncio
async def test_deep_health_never_exposes_heartbeat_hostname_or_pid(client, monkeypatch):
    redis_client = FakeHeartbeatRedis(
        {
            "clipia:workers:control": (
                _heartbeat(target="notebook", role="control", queue="control"),
                25,
            ),
            "clipia:workers:dispatch": (
                _heartbeat(target="notebook", role="dispatch", queue="dispatch"),
                25,
            ),
            "clipia:workers:notebook": (
                _heartbeat(target="notebook", role="render", queue="render.notebook"),
                24,
            ),
            "clipia:scheduler:beat": (
                _heartbeat(target="notebook", role="scheduler", queue="control"),
                55,
            ),
        }
    )
    monkeypatch.setattr(observability, "get_redis", lambda: redis_client)
    monkeypatch.setattr(observability, "_check_database", lambda: _async_result({"status": "up"}))
    monkeypatch.setattr(observability, "_check_redis", lambda: _async_result({"status": "up"}))
    monkeypatch.setattr(
        observability,
        "_check_storage",
        lambda: _async_result({"status": "up", "writable": True, "free_gb": 8.0}),
    )

    response = await client.get("/health/deep")

    assert response.status_code == 200
    serialized = response.text
    assert "private-host" not in serialized
    assert "4242" not in serialized
    assert response.json()["checks"]["celery"]["status"] == "up"


async def _async_result(value):
    return value
