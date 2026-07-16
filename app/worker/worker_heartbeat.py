"""Capacity heartbeat for the optional desktop render worker."""

import json
import logging
import os
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

from celery.signals import worker_ready, worker_shutdown

from app.config import settings
from app.redis_pool import get_redis

logger = logging.getLogger(__name__)


class HeartbeatRedis(Protocol):
    def set(self, key: str, value: str, *, ex: int) -> object: ...


@dataclass
class DesktopHeartbeatPublisher:
    """Publish the desktop render capacity using a TTL-backed Redis key."""

    redis_client: HeartbeatRedis
    key: str
    ttl_seconds: int
    interval_seconds: int
    hostname: str
    pid: int
    device: str
    now: Callable[[], datetime]
    _stop_event: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)

    def publish_once(self) -> None:
        payload = {
            "target": "desktop",
            "hostname": self.hostname,
            "pid": self.pid,
            "device": self.device,
            "updated_at": self.now().isoformat(),
        }
        self.redis_client.set(self.key, json.dumps(payload), ex=self.ttl_seconds)

    def run(self) -> None:
        """Refresh immediately, then at the configured interval until stopped."""
        while not self._stop_event.is_set():
            try:
                self.publish_once()
            except Exception:  # noqa: BLE001 - capacity loss must not terminate the render worker
                logger.exception("Failed to publish desktop render heartbeat")
            if self._stop_event.wait(self.interval_seconds):
                break

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self.run,
            daemon=True,
            name="desktop-render-heartbeat",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._thread = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _create_publisher() -> DesktopHeartbeatPublisher:
    return DesktopHeartbeatPublisher(
        redis_client=get_redis(),
        key=settings.DESKTOP_HEARTBEAT_KEY,
        ttl_seconds=settings.DESKTOP_HEARTBEAT_TTL_SECONDS,
        interval_seconds=settings.DESKTOP_HEARTBEAT_POLL_SECONDS,
        hostname=socket.gethostname(),
        pid=os.getpid(),
        device=settings.DEVICE,
        now=_utc_now,
    )


def _active_queue_names(sender: object | None) -> set[str]:
    task_consumer = getattr(sender, "task_consumer", None)
    queues = getattr(task_consumer, "queues", ())
    return {str(name) for queue in queues if (name := getattr(queue, "name", None)) is not None}


_publisher_lock = threading.Lock()
_active_publisher: DesktopHeartbeatPublisher | None = None


def on_worker_ready(sender: object | None = None, **_kwargs: object) -> None:
    """Start capacity publication only for the dedicated desktop render queue."""
    global _active_publisher

    if settings.WORKER_EXECUTION_TARGET != "desktop":
        return
    if _active_queue_names(sender) != {settings.RENDER_DESKTOP_QUEUE}:
        return

    with _publisher_lock:
        if _active_publisher is not None:
            return
        publisher = _create_publisher()
        _active_publisher = publisher
    try:
        publisher.start()
    except Exception:  # noqa: BLE001 - no heartbeat is safer than stopping the worker
        logger.exception("Failed to start desktop render heartbeat")
        with _publisher_lock:
            if _active_publisher is publisher:
                _active_publisher = None


def on_worker_shutdown(**_kwargs: object) -> None:
    """Stop the publisher so shutdown never leaves a background loop behind."""
    global _active_publisher

    with _publisher_lock:
        publisher = _active_publisher
        _active_publisher = None
    if publisher is not None:
        publisher.stop()


# Importing this module only registers handlers; threads begin after worker_ready.
worker_ready.connect(on_worker_ready, weak=False)
worker_shutdown.connect(on_worker_shutdown, weak=False)
