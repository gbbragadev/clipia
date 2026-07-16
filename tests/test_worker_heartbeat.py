import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.worker import worker_heartbeat
from app.worker.worker_heartbeat import DesktopHeartbeatPublisher

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"


class RecordingRedis:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int]] = []

    def set(self, key: str, value: str, *, ex: int) -> None:
        self.calls.append((key, value, ex))


def test_desktop_heartbeat_publishes_exact_payload_and_ttl() -> None:
    redis_client = RecordingRedis()
    publisher = DesktopHeartbeatPublisher(
        redis_client=redis_client,
        key="clipia:workers:desktop",
        ttl_seconds=90,
        interval_seconds=30,
        hostname="render-one",
        pid=4242,
        device="cuda",
        now=lambda: datetime(2026, 7, 16, 12, 30, tzinfo=timezone.utc),
    )

    publisher.publish_once()

    assert len(redis_client.calls) == 1
    key, raw_payload, ttl = redis_client.calls[0]
    assert key == "clipia:workers:desktop"
    assert ttl == 90
    assert json.loads(raw_payload) == {
        "target": "desktop",
        "hostname": "render-one",
        "pid": 4242,
        "device": "cuda",
        "updated_at": "2026-07-16T12:30:00+00:00",
    }


class SequencedEvent:
    def __init__(self) -> None:
        self.waits: list[int] = []

    def is_set(self) -> bool:
        return False

    def wait(self, seconds: int) -> bool:
        self.waits.append(seconds)
        return len(self.waits) == 2


def test_desktop_heartbeat_refreshes_every_thirty_seconds() -> None:
    redis_client = RecordingRedis()
    publisher = DesktopHeartbeatPublisher(
        redis_client=redis_client,
        key="clipia:workers:desktop",
        ttl_seconds=90,
        interval_seconds=30,
        hostname="render-one",
        pid=4242,
        device="cuda",
        now=lambda: datetime(2026, 7, 16, 12, 30, tzinfo=timezone.utc),
    )
    stop_event = SequencedEvent()
    publisher._stop_event = stop_event  # type: ignore[assignment]

    publisher.run()

    assert len(redis_client.calls) == 2
    assert stop_event.waits == [30, 30]


def test_importing_heartbeat_wiring_does_not_start_threads() -> None:
    code = """
import threading
def fail_start(self):
    raise AssertionError('thread started during import')
threading.Thread.start = fail_start
import app.worker.worker_heartbeat
"""

    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


class FakePublisher:
    def __init__(self) -> None:
        self.starts = 0
        self.stops = 0

    def start(self) -> None:
        self.starts += 1

    def stop(self) -> None:
        self.stops += 1


def _sender_for(*queues: str) -> SimpleNamespace:
    return SimpleNamespace(task_consumer=SimpleNamespace(queues=[SimpleNamespace(name=queue) for queue in queues]))


def test_desktop_render_worker_starts_and_stops_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    publisher = FakePublisher()
    monkeypatch.setattr(worker_heartbeat.settings, "WORKER_EXECUTION_TARGET", "desktop")
    monkeypatch.setattr(worker_heartbeat, "_create_publisher", lambda: publisher)
    monkeypatch.setattr(worker_heartbeat, "_active_publisher", None)

    worker_heartbeat.on_worker_ready(sender=_sender_for("render.desktop"))
    worker_heartbeat.on_worker_shutdown()

    assert publisher.starts == 1
    assert publisher.stops == 1
    assert worker_heartbeat._active_publisher is None


@pytest.mark.parametrize(
    ("execution_target", "queues"),
    [
        ("notebook", ("render.notebook",)),
        ("desktop", ("control",)),
        ("desktop", ("control", "render.desktop")),
    ],
)
def test_notebook_and_control_workers_do_not_publish_desktop_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
    execution_target: str,
    queues: tuple[str, ...],
) -> None:
    publisher = FakePublisher()
    monkeypatch.setattr(worker_heartbeat.settings, "WORKER_EXECUTION_TARGET", execution_target)
    monkeypatch.setattr(worker_heartbeat, "_create_publisher", lambda: publisher)
    monkeypatch.setattr(worker_heartbeat, "_active_publisher", None)

    worker_heartbeat.on_worker_ready(sender=_sender_for(*queues))

    assert publisher.starts == 0
    assert worker_heartbeat._active_publisher is None


def _script(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="utf-8")


def test_worker_launcher_subscribes_to_one_explicit_named_queue() -> None:
    script = _script("_run-worker.ps1")

    assert "ValidateSet('control', 'render.desktop', 'render.notebook')" in script
    assert "--queues=$Queue" in script
    assert "$env:WORKER_EXECUTION_TARGET = $ExecutionTarget" in script


def test_worker_launcher_redirects_attempts_then_appends_to_durable_logs() -> None:
    script = _script("_run-worker.ps1")

    assert "-RedirectStandardOutput $attemptOutputLog" in script
    assert "-RedirectStandardError $attemptErrorLog" in script
    assert "Merge-WorkerAttemptLog -AttemptPath $attemptOutputLog -DestinationPath $workerLog" in script
    assert "Merge-WorkerAttemptLog -AttemptPath $attemptErrorLog -DestinationPath $workerErrorLog" in script
    assert "-RedirectStandardOutput $workerLog" not in script
    assert "-RedirectStandardError $workerErrorLog" not in script


def test_worker_attempt_log_merge_preserves_previous_restarts(tmp_path: Path) -> None:
    helper = SCRIPTS / "worker-launcher-core.ps1"
    attempt_one = tmp_path / "attempt-one.tmp"
    attempt_two = tmp_path / "attempt-two.tmp"
    durable = tmp_path / "worker.log"
    command = f"""
$ErrorActionPreference = 'Stop'
. '{helper}'
[IO.File]::WriteAllText('{attempt_one}', 'first', [Text.UTF8Encoding]::new($false))
Merge-WorkerAttemptLog -AttemptPath '{attempt_one}' -DestinationPath '{durable}'
[IO.File]::WriteAllText('{attempt_two}', 'second', [Text.UTF8Encoding]::new($false))
Merge-WorkerAttemptLog -AttemptPath '{attempt_two}' -DestinationPath '{durable}'
if ([IO.File]::ReadAllText('{durable}') -ne 'firstsecond') {{ throw 'durable log was replaced' }}
if ((Test-Path '{attempt_one}') -or (Test-Path '{attempt_two}')) {{ throw 'attempt files were not removed' }}
"""

    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def test_notebook_launcher_is_cpu_only_single_concurrency_and_below_normal() -> None:
    script = _script("run-notebook-worker.ps1")
    generic_launcher = _script("_run-worker.ps1")

    assert "$env:DEVICE = 'cpu'" in script
    assert "$env:WORKER_EXECUTION_TARGET = 'notebook'" in script
    assert "'render.notebook'" in script
    assert "-Concurrency 1" in script
    assert "-PriorityClass 'BelowNormal'" in script
    assert "$workerProcess.PriorityClass" in generic_launcher


def test_qsv_benchmark_is_non_mutating_and_records_both_reference_renders() -> None:
    script = _script("benchmark-qsv.ps1")

    assert "Invoke-ReferenceRender -Codec 'libx264'" in script
    assert "Invoke-ReferenceRender -Codec 'h264_qsv'" in script
    assert "Get-FileHash" in script
    assert "ConvertTo-Json" in script
    assert "speedupPercent" in script
    assert "qualifiedForReview" in script
    assert "SetEnvironmentVariable" not in script
    assert "app/config.py" not in script
    assert ".env" not in script


@pytest.mark.parametrize(
    "script_name",
    [
        "_run-worker.ps1",
        "worker-launcher-core.ps1",
        "run-notebook-worker.ps1",
        "benchmark-qsv.ps1",
    ],
)
def test_worker_operational_scripts_parse_without_execution(script_name: str) -> None:
    path = SCRIPTS / script_name
    command = (
        "$errors=$null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{path}', [ref]$null, [ref]$errors) > $null; "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_ }; exit 1 }"
    )

    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
