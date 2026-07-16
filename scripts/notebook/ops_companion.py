from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MAX_STATUS_FILE_BYTES = 1024 * 1024


def _read_small_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_STATUS_FILE_BYTES:
            return None
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def desktop_health(redis_client: Any, heartbeat_key: str, max_ttl_seconds: int) -> dict[str, str]:
    try:
        raw = redis_client.get(heartbeat_key)
        ttl = int(redis_client.ttl(heartbeat_key))
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        payload = json.loads(raw) if isinstance(raw, str) else None
        healthy = (
            isinstance(payload, dict)
            and payload.get("target") == "desktop"
            and _parse_timestamp(payload.get("updated_at")) is not None
            and 0 < ttl <= max_ttl_seconds
        )
    except (TypeError, ValueError, UnicodeError, json.JSONDecodeError, OSError):
        healthy = False
    return {"status": "healthy" if healthy else "unhealthy"}


def backup_health(backup_root: Path, restore_result: Path, *, now: datetime | None = None) -> dict[str, Any]:
    checked_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    backup_ok = False
    try:
        versions = sorted((item for item in backup_root.iterdir() if item.is_dir()), reverse=True)
    except OSError:
        versions = []
    for version in versions:
        marker = _read_small_json(version / ".offsite-verified.json")
        verified_at = _parse_timestamp(marker.get("verified_at")) if marker else None
        if marker and marker.get("version") == version.name and verified_at is not None:
            backup_ok = checked_at - verified_at <= timedelta(hours=26)
            break

    restore = _read_small_json(restore_result)
    restored_at = _parse_timestamp(restore.get("completed_at")) if restore else None
    restore_ok = bool(
        restore
        and restore.get("status") == "complete"
        and restored_at is not None
        and checked_at - restored_at <= timedelta(days=35)
    )
    return {
        "status": "healthy" if backup_ok and restore_ok else "unhealthy",
        "checks": {"backup": "up" if backup_ok else "down", "restore": "up" if restore_ok else "down"},
    }


def disk_health(storage_root: Path, reserve_bytes: int) -> dict[str, str]:
    try:
        healthy = shutil.disk_usage(storage_root).free >= reserve_bytes
    except OSError:
        healthy = False
    return {"status": "healthy" if healthy else "unhealthy"}


class OpsHandler(BaseHTTPRequestHandler):
    redis_client: Any
    heartbeat_key: str
    heartbeat_ttl: int
    backup_root: Path
    restore_result: Path
    storage_root: Path
    reserve_bytes: int

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        if self.path == "/health/desktop":
            payload = desktop_health(self.redis_client, self.heartbeat_key, self.heartbeat_ttl)
        elif self.path == "/health/backup":
            payload = backup_health(self.backup_root, self.restore_result)
        elif self.path == "/health/disk":
            payload = disk_health(self.storage_root, self.reserve_bytes)
        else:
            self.send_error(404)
            return
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(200 if payload["status"] == "healthy" else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


def main() -> None:
    from redis import Redis

    redis_url = os.environ.get("REDIS_URL", "")
    backup_root = os.environ.get("BACKUP_ROOT", "")
    restore_result = os.environ.get("RESTORE_RESULT_PATH", "")
    storage_root = os.environ.get("STORAGE_DIR", "")
    if not all((redis_url, backup_root, restore_result, storage_root)):
        raise SystemExit("ops companion configuration incomplete")
    OpsHandler.redis_client = Redis.from_url(redis_url, decode_responses=True)
    OpsHandler.heartbeat_key = os.environ.get("DESKTOP_HEARTBEAT_KEY", "clipia:workers:desktop")
    OpsHandler.heartbeat_ttl = int(os.environ.get("DESKTOP_HEARTBEAT_TTL_SECONDS", "90"))
    OpsHandler.backup_root = Path(backup_root)
    OpsHandler.restore_result = Path(restore_result)
    OpsHandler.storage_root = Path(storage_root)
    OpsHandler.reserve_bytes = int(os.environ.get("DISK_RESERVE_BYTES", str(150 * 1024**3)))
    ThreadingHTTPServer(("127.0.0.1", 8090), OpsHandler).serve_forever()


if __name__ == "__main__":
    main()
