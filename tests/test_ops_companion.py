from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from scripts.notebook.ops_companion import backup_health, desktop_health, disk_health


class FakeRedis:
    def __init__(self, payload: str | None, ttl: int) -> None:
        self.payload = payload
        self.ttl_value = ttl

    def get(self, _key: str):
        return self.payload

    def ttl(self, _key: str) -> int:
        return self.ttl_value


def test_desktop_health_requires_ttl_backed_exact_target() -> None:
    valid = json.dumps({"target": "desktop", "updated_at": datetime.now(timezone.utc).isoformat()})
    assert desktop_health(FakeRedis(valid, 60), "heartbeat", 90) == {"status": "healthy"}
    assert desktop_health(FakeRedis(valid, -1), "heartbeat", 90) == {"status": "unhealthy"}
    assert desktop_health(FakeRedis('{"target":"notebook"}', 60), "heartbeat", 90) == {"status": "unhealthy"}


def test_backup_health_requires_recent_verified_backup_and_restore(tmp_path) -> None:
    now = datetime.now(timezone.utc)
    version = tmp_path / "20260716T010000Z"
    version.mkdir()
    (version / ".offsite-verified.json").write_text(
        json.dumps({"version": version.name, "verified_at": now.isoformat()}), encoding="utf-8"
    )
    restore = tmp_path / "restore.json"
    restore.write_text(json.dumps({"status": "complete", "completed_at": now.isoformat()}), encoding="utf-8")

    assert backup_health(tmp_path, restore, now=now) == {
        "status": "healthy",
        "checks": {"backup": "up", "restore": "up"},
    }

    restore.write_text(
        json.dumps({"status": "complete", "completed_at": (now - timedelta(days=40)).isoformat()}),
        encoding="utf-8",
    )
    assert backup_health(tmp_path, restore, now=now)["status"] == "unhealthy"


def test_disk_health_enforces_reserve_without_exposing_path(monkeypatch, tmp_path) -> None:
    usage = type("Usage", (), {"free": 200 * 1024**3})()
    monkeypatch.setattr("scripts.notebook.ops_companion.shutil.disk_usage", lambda _path: usage)
    assert disk_health(tmp_path, 150 * 1024**3) == {"status": "healthy"}
    assert "path" not in disk_health(tmp_path, 150 * 1024**3)
