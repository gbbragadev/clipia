import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.worker import worker_heartbeat
from app.worker.worker_heartbeat import WorkerHeartbeatPublisher

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"


class RecordingRedis:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int]] = []

    def set(self, key: str, value: str, *, ex: int) -> None:
        self.calls.append((key, value, ex))


def test_worker_heartbeat_publishes_validated_identity_and_ttl() -> None:
    redis_client = RecordingRedis()
    publisher = WorkerHeartbeatPublisher(
        redis_client=redis_client,
        key="clipia:workers:desktop",
        ttl_seconds=90,
        interval_seconds=30,
        hostname="render-one",
        pid=4242,
        device="cuda",
        revision="bed9ee8",
        now=lambda: datetime(2026, 7, 16, 12, 30, tzinfo=timezone.utc),
    )

    publisher.publish_once()

    assert len(redis_client.calls) == 1
    key, raw_payload, ttl = redis_client.calls[0]
    assert key == "clipia:workers:desktop"
    assert ttl == 90
    assert json.loads(raw_payload) == {
        "target": "desktop",
        "role": "render",
        "queue": "render.desktop",
        "hostname": "render-one",
        "pid": 4242,
        "device": "cuda",
        "revision": "bed9ee8",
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


def test_worker_heartbeat_refreshes_at_configured_interval() -> None:
    redis_client = RecordingRedis()
    publisher = WorkerHeartbeatPublisher(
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


@pytest.mark.parametrize(
    ("execution_target", "queue", "expected_target", "expected_role", "expected_key"),
    [
        ("notebook", "control", "notebook", "control", "clipia:workers:control"),
        ("notebook", "dispatch", "notebook", "dispatch", "clipia:workers:dispatch"),
        ("notebook", "render.notebook", "notebook", "render", "clipia:workers:notebook"),
        ("desktop", "render.desktop", "desktop", "render", "clipia:workers:desktop"),
    ],
)
def test_dedicated_worker_starts_and_stops_matching_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
    execution_target: str,
    queue: str,
    expected_target: str,
    expected_role: str,
    expected_key: str,
) -> None:
    publisher = FakePublisher()
    captured_specs = []
    monkeypatch.setattr(worker_heartbeat.settings, "WORKER_EXECUTION_TARGET", execution_target)
    monkeypatch.setattr(
        worker_heartbeat,
        "_create_publisher",
        lambda spec: captured_specs.append(spec) or publisher,
    )
    monkeypatch.setattr(worker_heartbeat, "_active_publisher", None)

    worker_heartbeat.on_worker_ready(sender=_sender_for(queue))
    worker_heartbeat.on_worker_shutdown()

    assert publisher.starts == 1
    assert publisher.stops == 1
    assert len(captured_specs) == 1
    assert captured_specs[0].target == expected_target
    assert captured_specs[0].role == expected_role
    assert captured_specs[0].queue == queue
    assert captured_specs[0].key == expected_key
    assert worker_heartbeat._active_publisher is None


@pytest.mark.parametrize(
    ("execution_target", "queues"),
    [
        ("desktop", ("render.notebook",)),
        ("notebook", ("render.desktop",)),
        ("desktop", ("control",)),
        ("desktop", ("control", "render.desktop")),
        ("notebook", ("unknown",)),
    ],
)
def test_mismatched_or_mixed_workers_do_not_publish_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
    execution_target: str,
    queues: tuple[str, ...],
) -> None:
    publisher = FakePublisher()
    monkeypatch.setattr(worker_heartbeat.settings, "WORKER_EXECUTION_TARGET", execution_target)
    monkeypatch.setattr(worker_heartbeat, "_create_publisher", lambda _spec: publisher)
    monkeypatch.setattr(worker_heartbeat, "_active_publisher", None)

    worker_heartbeat.on_worker_ready(sender=_sender_for(*queues))

    assert publisher.starts == 0
    assert worker_heartbeat._active_publisher is None


def _script(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="utf-8")


def test_worker_launcher_subscribes_to_one_explicit_named_queue() -> None:
    script = _script("_run-worker.ps1")

    assert "ValidateSet('control', 'dispatch', 'render.desktop', 'render.notebook')" in script
    assert "--queues=$Queue" in script
    assert "$env:WORKER_EXECUTION_TARGET = $ExecutionTarget" in script
    assert "celerybeat-schedule" not in script


def test_beat_has_a_dedicated_supervised_launcher() -> None:
    script = _script("_run-beat.ps1")
    runner = (SCRIPTS / "notebook" / "run-service-task.ps1").read_text(encoding="utf-8")

    assert "while ($true)" in script
    assert "app.worker.celery_app', 'beat'" in script
    assert "Beat encerrou; reiniciando" in script
    assert "'Clipia-Beat'" in runner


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
