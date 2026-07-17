import asyncio

import pytest

from app.api import routes as api_routes


class _Pipeline:
    def __init__(self, redis, batches: list[tuple[str, ...]]):
        self.redis = redis
        self.batches = batches
        self.keys: list[str] = []

    def hgetall(self, key: str):
        self.keys.append(key)
        return self

    def execute(self):
        self.batches.append(tuple(self.keys))
        return [dict(self.redis.data.get(key, {})) for key in self.keys]


@pytest.fixture(autouse=True)
def _clear_queue_snapshot_cache():
    api_routes._QUEUE_SNAPSHOT_CACHE.clear()
    yield
    api_routes._QUEUE_SNAPSHOT_CACHE.clear()


def _install_pipeline_spy(monkeypatch, redis) -> list[tuple[str, ...]]:
    batches: list[tuple[str, ...]] = []

    def pipeline(*, transaction: bool):
        assert transaction is False
        return _Pipeline(redis, batches)

    monkeypatch.setattr(redis, "pipeline", pipeline, raising=False)
    return batches


@pytest.mark.asyncio
async def test_list_jobs_fetches_all_user_hashes_in_one_redis_pipeline(
    client, app, job_factory, verified_user, auth_headers, monkeypatch
):
    jobs = [await job_factory(status="completed") for _ in range(5)]
    for job in jobs:
        app.state.fake_redis.hset(f"job:{job.id}", mapping={"status": "completed"})
    batches = _install_pipeline_spy(monkeypatch, app.state.fake_redis)

    response = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))

    assert response.status_code == 200
    assert len(response.json()) == 5
    assert len(batches) == 1
    assert set(batches[0]) == {f"job:{job.id}" for job in jobs}


@pytest.mark.asyncio
async def test_list_jobs_reuses_global_queue_snapshot_within_ttl(
    client, app, job_factory, verified_user, auth_headers, monkeypatch
):
    jobs = [await job_factory(status="queued") for _ in range(2)]
    for job in jobs:
        app.state.fake_redis.hset(f"job:{job.id}", mapping={"status": "queued"})
    batches = _install_pipeline_spy(monkeypatch, app.state.fake_redis)

    first = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))
    second = await client.get("/api/v1/jobs", headers=auth_headers(verified_user))

    assert first.status_code == second.status_code == 200
    # Each response refreshes the user's real-time hashes. The global queue is
    # read only once: 2 request batches + 1 shared queue batch, not 4 batches.
    assert len(batches) == 3
    assert all(len(batch) == 2 for batch in batches)


@pytest.mark.asyncio
async def test_snapshot_cache_single_flights_concurrent_loads():
    cache = api_routes._AsyncSnapshotCache(ttl_seconds=2.0)
    gate = asyncio.Event()
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        await gate.wait()
        return ("snapshot",)

    first = asyncio.create_task(cache.get("queue", loader))
    second = asyncio.create_task(cache.get("queue", loader))
    await asyncio.sleep(0)
    gate.set()

    assert await asyncio.gather(first, second) == [("snapshot",), ("snapshot",)]
    assert calls == 1


def test_snapshot_cache_hit_is_not_bound_to_first_event_loop():
    cache = api_routes._AsyncSnapshotCache(ttl_seconds=2.0)
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        return ("snapshot",)

    assert asyncio.run(cache.get("queue", loader)) == ("snapshot",)
    assert asyncio.run(cache.get("queue", loader)) == ("snapshot",)
    assert calls == 1
