from __future__ import annotations

import asyncio
import json
import math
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
DISPATCH_QUEUE = "dispatch"
MAX_WAKE_WAIT_SECONDS = 180.0
_ROUTING_DECISION_TTL_CAP_SECONDS = 90
_RELEASE_ROUTING_CYCLE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""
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
    GIT_SHA: str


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
        and payload.get("role") == "render"
        and payload.get("queue") == settings.RENDER_DESKTOP_QUEUE
        and payload.get("revision") == settings.GIT_SHA
        and 0 < ttl <= settings.DESKTOP_HEARTBEAT_TTL_SECONDS
    )


def _routing_key(kind: str, settings: RoutingSettings) -> str:
    return f"clipia:routing:{kind}:{settings.GIT_SHA}"


def _cached_execution_target(
    redis_client: DesktopHeartbeatStore,
    settings: RoutingSettings,
) -> ExecutionTarget | None:
    key = _routing_key("decision", settings)
    try:
        raw_payload = redis_client.get(key)
        ttl = int(redis_client.ttl(key))
        payload = json.loads(raw_payload) if raw_payload else None
    except Exception:  # noqa: BLE001 - a cache miss must not block notebook fallback
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("revision") != settings.GIT_SHA
        or payload.get("target") not in {"desktop", "notebook"}
        or ttl <= 0
    ):
        return None
    return payload["target"]


def _release_owned_routing_cycle(redis_client: DesktopHeartbeatStore, key: str, token: str) -> None:
    try:
        evaluate = getattr(redis_client, "eval", None)
        if callable(evaluate):
            evaluate(_RELEASE_ROUTING_CYCLE_LUA, 1, key, token)
            return
        current = redis_client.get(key)
        if isinstance(current, bytes):
            current = current.decode("utf-8", errors="replace")
        if current == token:
            delete = getattr(redis_client, "delete", None)
            if callable(delete):
                delete(key)
    except Exception:  # noqa: BLE001 - expiry is the final lock-release fallback
        return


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


def choose_execution_target_coalesced(routing: ExecutionRoutingDependencies) -> ExecutionTarget:
    """Share one revision-scoped WoL/fallback cycle across all dispatch publishers.

    The SQL outbox still persists the winner per row. Redis only coalesces an
    expensive external decision, so losing this cache safely falls back to the
    notebook instead of losing or duplicating an operation.
    """
    redis_client = routing.redis_client
    settings = routing.settings
    if _has_fresh_desktop_heartbeat(redis_client, settings):
        return "desktop"
    if _cached_execution_target(redis_client, settings) == "notebook":
        return "notebook"

    timeout = min(MAX_WAKE_WAIT_SECONDS, max(0.0, float(settings.DESKTOP_WAKE_TIMEOUT_SECONDS)))
    poll_interval = max(0.001, float(settings.DESKTOP_HEARTBEAT_POLL_SECONDS))
    cycle_key = _routing_key("cycle", settings)
    cycle_token = str(uuid.uuid4())
    cycle_ttl = max(1, math.ceil(timeout + poll_interval + 5))
    cache_ttl = max(1, min(int(settings.DESKTOP_HEARTBEAT_TTL_SECONDS), _ROUTING_DECISION_TTL_CAP_SECONDS))
    coordination_deadline = routing.clock() + timeout + poll_interval

    while True:
        # Re-check before acquiring: the previous owner publishes its decision
        # immediately before compare-and-delete. Without this check a waiter can
        # win the just-released lock and send a duplicate magic packet.
        if _has_fresh_desktop_heartbeat(redis_client, settings):
            return "desktop"
        if _cached_execution_target(redis_client, settings) == "notebook":
            return "notebook"
        try:
            acquired = bool(
                getattr(redis_client, "set")(
                    cycle_key,
                    cycle_token,
                    nx=True,
                    ex=cycle_ttl,
                )
            )
        except Exception:  # noqa: BLE001 - Redis outage makes desktop readiness unverifiable
            return "notebook"

        if acquired:
            target: ExecutionTarget = "notebook"
            try:
                target = choose_execution_target(
                    redis_client,
                    routing.wake_sender,
                    routing.wait,
                    settings,
                    clock=routing.clock,
                )
                payload = json.dumps({"target": target, "revision": settings.GIT_SHA})
                getattr(redis_client, "set")(
                    _routing_key("decision", settings),
                    payload,
                    ex=cache_ttl,
                )
                return target
            except Exception:  # noqa: BLE001 - route conservatively when coordination fails
                return target
            finally:
                _release_owned_routing_cycle(redis_client, cycle_key, cycle_token)

        if _has_fresh_desktop_heartbeat(redis_client, settings):
            return "desktop"
        if _cached_execution_target(redis_client, settings) == "notebook":
            return "notebook"
        remaining = coordination_deadline - routing.clock()
        if remaining <= 0:
            return "notebook"
        duration = min(poll_interval, remaining)
        if not _wait_before_deadline(routing.wait, duration, coordination_deadline, routing.clock):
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
    execution_target: ExecutionTarget | None = None,
    publisher_token: uuid.UUID | None = None,
) -> JobDispatch:
    """Persist the first target decision and always return the stored winner."""
    dispatch = await session.get(JobDispatch, dispatch_id, populate_existing=True)
    if dispatch is None:
        raise ValueError("dispatch is missing")
    if dispatch.execution_target is not None:
        return dispatch

    target = execution_target
    if target is None:
        target = await asyncio.to_thread(
            choose_execution_target,
            routing.redis_client,
            routing.wake_sender,
            routing.wait,
            routing.settings,
            clock=routing.clock,
        )
    decided_at = datetime.now(timezone.utc)
    ownership_predicates = [
        JobDispatch.id == dispatch_id,
        JobDispatch.execution_target.is_(None),
        JobDispatch.state.in_({"pending", "published"}),
        JobDispatch.claimed_at.is_(None),
    ]
    if publisher_token is not None:
        ownership_predicates.append(JobDispatch.publisher_token == publisher_token)
    await session.execute(
        update(JobDispatch).where(*ownership_predicates).values(execution_target=target, route_decided_at=decided_at)
    )
    await session.commit()
    persisted = await session.get(JobDispatch, dispatch_id, populate_existing=True)
    if persisted is None or persisted.execution_target is None:
        raise RuntimeError("dispatch execution target was not persisted")
    return persisted
