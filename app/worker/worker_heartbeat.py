"""TTL-backed readiness heartbeats for dedicated Celery workers."""

import json
import logging
import os
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal, Protocol

from celery.signals import worker_ready, worker_shutdown

from app.config import settings
from app.redis_pool import get_redis

logger = logging.getLogger(__name__)


class HeartbeatRedis(Protocol):
    def set(self, key: str, value: str, *, ex: int) -> object: ...


WorkerTarget = Literal["desktop", "notebook"]
WorkerRole = Literal["control", "dispatch", "render"]


@dataclass(frozen=True)
class WorkerHeartbeatSpec:
    key: str
    ttl_seconds: int
    interval_seconds: int
    target: WorkerTarget
    role: WorkerRole
    queue: str


@dataclass
class WorkerHeartbeatPublisher:
    """Publish one worker's queue capability using a TTL-backed Redis key."""

    redis_client: HeartbeatRedis
    key: str
    ttl_seconds: int
    interval_seconds: int
    hostname: str
    pid: int
    device: str
    now: Callable[[], datetime]
    target: WorkerTarget = "desktop"
    role: WorkerRole = "render"
    queue: str = "render.desktop"
    revision: str = "unknown"
    _stop_event: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)

    def publish_once(self) -> None:
        payload = {
            "target": self.target,
            "role": self.role,
            "queue": self.queue,
            "hostname": self.hostname,
            "pid": self.pid,
            "device": self.device,
            "revision": self.revision,
            "updated_at": self.now().isoformat(),
        }
        self.redis_client.set(self.key, json.dumps(payload), ex=self.ttl_seconds)

    def run(self) -> None:
        """Refresh immediately, then at the configured interval until stopped."""
        while not self._stop_event.is_set():
            try:
                self.publish_once()
            except Exception:  # noqa: BLE001 - readiness loss must not terminate the worker
                logger.exception("Failed to publish worker heartbeat")
            if self._stop_event.wait(self.interval_seconds):
                break

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self.run,
            daemon=True,
            name=f"{self.queue}-heartbeat",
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


def _heartbeat_spec_for_queues(queues: set[str]) -> WorkerHeartbeatSpec | None:
    """Return a publisher spec only for one supported, dedicated queue."""
    if queues == {settings.CONTROL_QUEUE} and settings.WORKER_EXECUTION_TARGET == "notebook":
        return WorkerHeartbeatSpec(
            key=settings.CONTROL_HEARTBEAT_KEY,
            ttl_seconds=settings.LOCAL_WORKER_HEARTBEAT_TTL_SECONDS,
            interval_seconds=settings.LOCAL_WORKER_HEARTBEAT_POLL_SECONDS,
            target="notebook",
            role="control",
            queue=settings.CONTROL_QUEUE,
        )
    if queues == {settings.DISPATCH_QUEUE} and settings.WORKER_EXECUTION_TARGET == "notebook":
        return WorkerHeartbeatSpec(
            key=settings.DISPATCH_HEARTBEAT_KEY,
            ttl_seconds=settings.LOCAL_WORKER_HEARTBEAT_TTL_SECONDS,
            interval_seconds=settings.LOCAL_WORKER_HEARTBEAT_POLL_SECONDS,
            target="notebook",
            role="dispatch",
            queue=settings.DISPATCH_QUEUE,
        )
    if queues == {settings.RENDER_NOTEBOOK_QUEUE} and settings.WORKER_EXECUTION_TARGET == "notebook":
        return WorkerHeartbeatSpec(
            key=settings.NOTEBOOK_HEARTBEAT_KEY,
            ttl_seconds=settings.LOCAL_WORKER_HEARTBEAT_TTL_SECONDS,
            interval_seconds=settings.LOCAL_WORKER_HEARTBEAT_POLL_SECONDS,
            target="notebook",
            role="render",
            queue=settings.RENDER_NOTEBOOK_QUEUE,
        )
    if queues == {settings.RENDER_DESKTOP_QUEUE} and settings.WORKER_EXECUTION_TARGET == "desktop":
        return WorkerHeartbeatSpec(
            key=settings.DESKTOP_HEARTBEAT_KEY,
            ttl_seconds=settings.DESKTOP_HEARTBEAT_TTL_SECONDS,
            interval_seconds=settings.DESKTOP_HEARTBEAT_POLL_SECONDS,
            target="desktop",
            role="render",
            queue=settings.RENDER_DESKTOP_QUEUE,
        )
    return None


def _create_publisher(spec: WorkerHeartbeatSpec) -> WorkerHeartbeatPublisher:
    return WorkerHeartbeatPublisher(
        redis_client=get_redis(),
        key=spec.key,
        ttl_seconds=spec.ttl_seconds,
        interval_seconds=spec.interval_seconds,
        hostname=socket.gethostname(),
        pid=os.getpid(),
        device=settings.DEVICE,
        now=_utc_now,
        target=spec.target,
        role=spec.role,
        queue=spec.queue,
        revision=settings.GIT_SHA,
    )


def _active_queue_names(sender: object | None) -> set[str]:
    task_consumer = getattr(sender, "task_consumer", None)
    queues = getattr(task_consumer, "queues", ())
    return {str(name) for queue in queues if (name := getattr(queue, "name", None)) is not None}


_publisher_lock = threading.Lock()
_active_publisher: WorkerHeartbeatPublisher | None = None


def on_worker_ready(sender: object | None = None, **_kwargs: object) -> None:
    """Start publication only for a supported dedicated worker queue."""
    global _active_publisher

    spec = _heartbeat_spec_for_queues(_active_queue_names(sender))
    if spec is None:
        return

    with _publisher_lock:
        if _active_publisher is not None:
            return
        publisher = _create_publisher(spec)
        _active_publisher = publisher
    try:
        publisher.start()
    except Exception:  # noqa: BLE001 - no heartbeat is safer than stopping the worker
        logger.exception("Failed to start worker heartbeat")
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

# Compatibility for callers that imported the old desktop-specific name.
DesktopHeartbeatPublisher = WorkerHeartbeatPublisher
