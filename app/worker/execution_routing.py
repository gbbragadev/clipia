from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Literal, Protocol

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import JobDispatch

ExecutionTarget = Literal["desktop", "notebook"]


class RoutingSettings(Protocol):
    DESKTOP_HEARTBEAT_KEY: str
    DESKTOP_HEARTBEAT_TTL_SECONDS: int
    DESKTOP_WAKE_TIMEOUT_SECONDS: int
    DESKTOP_HEARTBEAT_POLL_SECONDS: int
    RENDER_DESKTOP_QUEUE: str
    RENDER_NOTEBOOK_QUEUE: str
    DESKTOP_WOL_MAC: str
    DESKTOP_WOL_BROADCAST: str


def _has_fresh_desktop_heartbeat(redis_client, settings: RoutingSettings) -> bool:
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


def choose_execution_target(
    redis_client,
    wake_sender: Callable[[], object],
    wait: Callable[[float], object],
    settings: RoutingSettings,
) -> ExecutionTarget:
    """Choose the desktop while its TTL-backed heartbeat is fresh, else wake and fall back."""
    if _has_fresh_desktop_heartbeat(redis_client, settings):
        return "desktop"

    if wake_sender() is False:
        return "notebook"
    waited = 0.0
    timeout = max(0.0, float(settings.DESKTOP_WAKE_TIMEOUT_SECONDS))
    poll_interval = max(0.001, float(settings.DESKTOP_HEARTBEAT_POLL_SECONDS))
    while waited < timeout:
        duration = min(poll_interval, timeout - waited)
        wait(duration)
        waited += duration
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


def execution_queue(target: ExecutionTarget, settings: RoutingSettings) -> str:
    if target == "desktop":
        return settings.RENDER_DESKTOP_QUEUE
    return settings.RENDER_NOTEBOOK_QUEUE


async def ensure_dispatch_execution_target(
    session: AsyncSession,
    dispatch_id,
    *,
    redis_client,
    wake_sender: Callable[[], object],
    wait: Callable[[float], object],
    settings: RoutingSettings,
) -> JobDispatch:
    """Persist the first target decision and always return the stored winner."""
    dispatch = await session.get(JobDispatch, dispatch_id, populate_existing=True)
    if dispatch is None:
        raise ValueError("dispatch is missing")
    if dispatch.execution_target is not None:
        return dispatch

    target = await asyncio.to_thread(
        choose_execution_target,
        redis_client,
        wake_sender,
        wait,
        settings,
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
