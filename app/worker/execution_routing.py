from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Protocol

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import JobDispatch

ExecutionTarget = Literal["desktop", "notebook"]
MAX_WAKE_WAIT_SECONDS = 180.0
WakeSender = Callable[[], bool | None]
Waiter = Callable[[float], object]
MonotonicClock = Callable[[], float]


class DesktopHeartbeatStore(Protocol):
    def get(self, key: str) -> str | bytes | None: ...

    def ttl(self, key: str) -> int: ...


class RoutingSettings(Protocol):
    DESKTOP_HEARTBEAT_KEY: str
    DESKTOP_HEARTBEAT_TTL_SECONDS: int
    DESKTOP_WAKE_TIMEOUT_SECONDS: float
    DESKTOP_HEARTBEAT_POLL_SECONDS: float
    RENDER_DESKTOP_QUEUE: str
    RENDER_NOTEBOOK_QUEUE: str
    DESKTOP_WOL_MAC: str
    DESKTOP_WOL_BROADCAST: str


@dataclass(frozen=True)
class ExecutionRoutingDependencies:
    redis_client: DesktopHeartbeatStore
    wake_sender: WakeSender
    wait: Waiter
    settings: RoutingSettings
    clock: MonotonicClock = time.monotonic


class _UnavailableHeartbeatStore:
    def get(self, _key: str) -> None:
        return None

    def ttl(self, _key: str) -> int:
        return -2


def _wake_disabled() -> bool:
    return False


def _unreachable_wait(_seconds: float) -> None:
    return None


def build_execution_routing_dependencies(
    redis_client: DesktopHeartbeatStore,
    settings: RoutingSettings,
) -> ExecutionRoutingDependencies:
    def wake_desktop() -> bool:
        return send_wake_on_lan(settings.DESKTOP_WOL_MAC, settings.DESKTOP_WOL_BROADCAST)

    return ExecutionRoutingDependencies(
        redis_client=redis_client,
        wake_sender=wake_desktop,
        wait=time.sleep,
        settings=settings,
    )


def notebook_fallback_routing_dependencies(settings: RoutingSettings) -> ExecutionRoutingDependencies:
    """Compatibility dependency set for callers that have no routing infrastructure."""
    return ExecutionRoutingDependencies(
        redis_client=_UnavailableHeartbeatStore(),
        wake_sender=_wake_disabled,
        wait=_unreachable_wait,
        settings=settings,
    )


def _has_fresh_desktop_heartbeat(redis_client: DesktopHeartbeatStore, settings: RoutingSettings) -> bool:
    try:
        raw_payload = redis_client.get(settings.DESKTOP_HEARTBEAT_KEY)
        ttl = int(redis_client.ttl(settings.DESKTOP_HEARTBEAT_KEY))
        payload = json.loads(raw_payload) if raw_payload else None
    except Exception:  # noqa: BLE001 - Redis unavailability is a normal notebook fallback condition
        return False
    return (
        isinstance(payload, dict)
        and payload.get("target") == "desktop"
        and 0 < ttl <= settings.DESKTOP_HEARTBEAT_TTL_SECONDS
    )


def _wait_before_deadline(
    wait: Waiter,
    duration: float,
    deadline: float,
    clock: MonotonicClock,
) -> bool:
    """Run an injected waiter without letting it hold routing past the deadline."""
    finished = threading.Event()
    failures: list[BaseException] = []

    def run_waiter() -> None:
        try:
            wait(duration)
        except BaseException as exc:  # noqa: BLE001 - preserve injected waiter failures
            failures.append(exc)
        finally:
            finished.set()

    threading.Thread(target=run_waiter, name="clipia-routing-wait", daemon=True).start()
    remaining = max(0.0, deadline - clock())
    if not finished.wait(remaining):
        return False
    if failures:
        raise failures[0]
    return clock() <= deadline


def choose_execution_target(
    redis_client: DesktopHeartbeatStore,
    wake_sender: WakeSender,
    wait: Waiter,
    settings: RoutingSettings,
    *,
    clock: MonotonicClock = time.monotonic,
) -> ExecutionTarget:
    """Choose the desktop while its TTL-backed heartbeat is fresh, else wake and fall back."""
    if _has_fresh_desktop_heartbeat(redis_client, settings):
        return "desktop"

    if wake_sender() is False:
        return "notebook"
    timeout = min(MAX_WAKE_WAIT_SECONDS, max(0.0, float(settings.DESKTOP_WAKE_TIMEOUT_SECONDS)))
    poll_interval = max(0.001, float(settings.DESKTOP_HEARTBEAT_POLL_SECONDS))
    deadline = clock() + timeout
    while (remaining := deadline - clock()) > 0:
        duration = min(poll_interval, remaining)
        if not _wait_before_deadline(wait, duration, deadline, clock):
            break
        if _has_fresh_desktop_heartbeat(redis_client, settings):
            return "desktop"
    return "notebook"


def send_wake_on_lan(mac_address: str, broadcast: str, port: int = 9) -> bool:
    """Send one standard magic packet, returning False when WoL is not configured/reachable."""
    normalized = mac_address.replace(":", "").replace("-", "").replace(".", "").strip()
    if len(normalized) != 12:
        return False
    try:
        hardware_address = bytes.fromhex(normalized)
        packet = b"\xff" * 6 + hardware_address * 16
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as wol_socket:
            wol_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            wol_socket.sendto(packet, (broadcast, port))
    except (OSError, ValueError):
        return False
    return True


def execution_queue(target: str | None, settings: RoutingSettings) -> str:
    if target == "desktop":
        return settings.RENDER_DESKTOP_QUEUE
    if target == "notebook":
        return settings.RENDER_NOTEBOOK_QUEUE
    raise ValueError(f"unsupported execution target: {target!r}")


async def ensure_dispatch_execution_target(
    session: AsyncSession,
    dispatch_id: uuid.UUID,
    *,
    routing: ExecutionRoutingDependencies,
) -> JobDispatch:
    """Persist the first target decision and always return the stored winner."""
    dispatch = await session.get(JobDispatch, dispatch_id, populate_existing=True)
    if dispatch is None:
        raise ValueError("dispatch is missing")
    if dispatch.execution_target is not None:
        return dispatch

    target = await asyncio.to_thread(
        choose_execution_target,
        routing.redis_client,
        routing.wake_sender,
        routing.wait,
        routing.settings,
        clock=routing.clock,
    )
    decided_at = datetime.now(timezone.utc)
    await session.execute(
        update(JobDispatch)
        .where(JobDispatch.id == dispatch_id, JobDispatch.execution_target.is_(None))
        .values(execution_target=target, route_decided_at=decided_at)
    )
    await session.commit()
    persisted = await session.get(JobDispatch, dispatch_id, populate_existing=True)
    if persisted is None or persisted.execution_target is None:
        raise RuntimeError("dispatch execution target was not persisted")
    return persisted
