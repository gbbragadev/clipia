from __future__ import annotations

import inspect
from dataclasses import dataclass

import pytest

from app.worker import tasks as worker_tasks
from app.worker.notebook_admission import (
    GIB,
    AdmissionDecision,
    RenderTelemetry,
    enforce_notebook_render_admission,
    evaluate_render_admission,
)


@dataclass
class FakeSampler:
    telemetry: RenderTelemetry
    calls: int = 0

    def snapshot(self) -> RenderTelemetry:
        self.calls += 1
        return self.telemetry


class RetryRaised(Exception):
    pass


class FakeTask:
    def __init__(self, retries: int = 0) -> None:
        self.request = type("Request", (), {"retries": retries})()
        self.retry_calls: list[dict] = []

    def retry(self, **kwargs):
        self.retry_calls.append(kwargs)
        raise RetryRaised


def test_desktop_bypasses_telemetry() -> None:
    sampler = FakeSampler(RenderTelemetry(ac_connected=False, available_ram_bytes=0, cpu_percent=100))
    task = FakeTask()

    decision = enforce_notebook_render_admission(task, sampler=sampler, execution_target="desktop")

    assert decision == AdmissionDecision(allowed=True, reason="not_notebook")
    assert sampler.calls == 0
    assert task.retry_calls == []


@pytest.mark.parametrize(
    ("telemetry", "reason"),
    [
        (RenderTelemetry(ac_connected=False, available_ram_bytes=8 * GIB, cpu_percent=10), "ac_disconnected"),
        (RenderTelemetry(ac_connected=True, available_ram_bytes=GIB, cpu_percent=10), "ram_below_reserve"),
        (RenderTelemetry(ac_connected=True, available_ram_bytes=8 * GIB, cpu_percent=71), "cpu_sustained_high"),
    ],
)
def test_notebook_hard_limits_retry_without_running(telemetry: RenderTelemetry, reason: str) -> None:
    task = FakeTask()
    with pytest.raises(RetryRaised):
        enforce_notebook_render_admission(
            task,
            sampler=FakeSampler(telemetry),
            execution_target="notebook",
        )
    assert task.retry_calls == [{"countdown": 60, "max_retries": None}]
    assert evaluate_render_admission("notebook", telemetry, unknown_attempts=0).reason == reason


def test_unknown_telemetry_fails_safe_then_bypasses_after_three_retries() -> None:
    telemetry = RenderTelemetry(ac_connected=None, available_ram_bytes=None, cpu_percent=None)
    with pytest.raises(RetryRaised):
        enforce_notebook_render_admission(
            FakeTask(retries=2), sampler=FakeSampler(telemetry), execution_target="notebook"
        )

    decision = enforce_notebook_render_admission(
        FakeTask(retries=3), sampler=FakeSampler(telemetry), execution_target="notebook"
    )
    assert decision == AdmissionDecision(allowed=True, reason="telemetry_unknown_bypass")


def test_exact_thresholds_are_admitted() -> None:
    decision = evaluate_render_admission(
        "notebook",
        RenderTelemetry(ac_connected=True, available_ram_bytes=6 * GIB, cpu_percent=70),
        unknown_attempts=0,
    )
    assert decision == AdmissionDecision(allowed=True, reason="admitted")


def test_guard_precedes_compose_mutation_and_rerender_claim() -> None:
    compose = inspect.getsource(worker_tasks.task_compose_video)
    rerender = inspect.getsource(worker_tasks.task_rerender_video)
    assert compose.index("enforce_notebook_render_admission") < compose.index("_update_job")
    assert rerender.index("enforce_notebook_render_admission") < rerender.index("_claim_rerender_operation")
