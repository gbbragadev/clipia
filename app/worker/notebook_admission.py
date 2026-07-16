from __future__ import annotations

import ctypes
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)

GIB = 1024**3
MIN_AVAILABLE_RAM_BYTES = 6 * GIB
MAX_SUSTAINED_CPU_PERCENT = 70.0
UNKNOWN_RETRY_LIMIT = 3
ADMISSION_RETRY_SECONDS = 60


@dataclass(frozen=True)
class RenderTelemetry:
    ac_connected: bool | None
    available_ram_bytes: int | None
    cpu_percent: float | None


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    reason: str


class TelemetrySampler(Protocol):
    def snapshot(self) -> RenderTelemetry: ...


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]


def _filetime_value(value: _FileTime) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


class WindowsTelemetrySampler:
    def __init__(self, *, cpu_samples: int = 3, cpu_interval_seconds: float = 0.5) -> None:
        self.cpu_samples = max(1, cpu_samples)
        self.cpu_interval_seconds = max(0.05, cpu_interval_seconds)

    def snapshot(self) -> RenderTelemetry:
        if sys.platform != "win32":
            return RenderTelemetry(None, None, None)
        return RenderTelemetry(
            ac_connected=self._ac_connected(),
            available_ram_bytes=self._available_ram(),
            cpu_percent=self._sustained_cpu(),
        )

    @staticmethod
    def _ac_connected() -> bool | None:
        try:
            status = _SystemPowerStatus()
            if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
                return None
            if status.ACLineStatus == 1:
                return True
            if status.ACLineStatus == 0:
                return False
        except (AttributeError, OSError):
            pass
        return None

    @staticmethod
    def _available_ram() -> int | None:
        try:
            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys)
        except (AttributeError, OSError):
            pass
        return None

    @staticmethod
    def _system_times() -> tuple[int, int, int] | None:
        try:
            idle = _FileTime()
            kernel = _FileTime()
            user = _FileTime()
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                return None
            return _filetime_value(idle), _filetime_value(kernel), _filetime_value(user)
        except (AttributeError, OSError):
            return None

    def _sustained_cpu(self) -> float | None:
        percentages: list[float] = []
        before = self._system_times()
        if before is None:
            return None
        for _ in range(self.cpu_samples):
            time.sleep(self.cpu_interval_seconds)
            after = self._system_times()
            if after is None:
                return None
            idle_delta = after[0] - before[0]
            total_delta = (after[1] - before[1]) + (after[2] - before[2])
            if total_delta <= 0:
                return None
            busy = max(0, total_delta - idle_delta)
            percentages.append(min(100.0, max(0.0, busy * 100.0 / total_delta)))
            before = after
        return sum(percentages) / len(percentages)


def evaluate_render_admission(
    execution_target: str,
    telemetry: RenderTelemetry,
    *,
    unknown_attempts: int,
) -> AdmissionDecision:
    if execution_target != "notebook":
        return AdmissionDecision(True, "not_notebook")
    if telemetry.ac_connected is False:
        return AdmissionDecision(False, "ac_disconnected")
    if telemetry.available_ram_bytes is not None and telemetry.available_ram_bytes < MIN_AVAILABLE_RAM_BYTES:
        return AdmissionDecision(False, "ram_below_reserve")
    if telemetry.cpu_percent is not None and telemetry.cpu_percent > MAX_SUSTAINED_CPU_PERCENT:
        return AdmissionDecision(False, "cpu_sustained_high")
    if telemetry.ac_connected is None or telemetry.available_ram_bytes is None or telemetry.cpu_percent is None:
        if unknown_attempts < UNKNOWN_RETRY_LIMIT:
            return AdmissionDecision(False, "telemetry_unknown")
        return AdmissionDecision(True, "telemetry_unknown_bypass")
    return AdmissionDecision(True, "admitted")


def enforce_notebook_render_admission(
    task,
    *,
    sampler: TelemetrySampler | None = None,
    execution_target: str | None = None,
) -> AdmissionDecision:
    target = execution_target or os.getenv("WORKER_EXECUTION_TARGET", "desktop")
    if target != "notebook":
        return AdmissionDecision(True, "not_notebook")
    telemetry_sampler = sampler or WindowsTelemetrySampler()
    retries = int(getattr(getattr(task, "request", None), "retries", 0) or 0)
    decision = evaluate_render_admission(target, telemetry_sampler.snapshot(), unknown_attempts=retries)
    if decision.allowed:
        if decision.reason == "telemetry_unknown_bypass":
            logger.warning("render_admission=%s", decision.reason)
        return decision
    logger.info("render_admission=%s", decision.reason)
    task.retry(countdown=ADMISSION_RETRY_SECONDS, max_retries=None)
    return decision
