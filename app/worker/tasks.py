import asyncio
import json
import logging
import shutil
import smtplib
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path

from celery.exceptions import Ignore, SoftTimeLimitExceeded

from app.auth.email import send_video_ready_email
from app.config import settings
from app.redis_pool import get_redis
from app.services.compositor import compose_short
from app.services.image_provider import ModerationBlockedError, OpenAIImageProvider
from app.services.media import download_media, order_candidates, search_media_for_scene
from app.services.outro import append_outro
from app.services.scriptwriter import generate_script
from app.services.transcriber import transcribe_with_timestamps
from app.services.tts import synthesize_narration
from app.templates import get_template
from app.utils.files import bytes_to_gb, cleanup_job_dir, get_job_dir, get_output_dir, remove_path
from app.worker.celery_app import celery_app
from app.worker.execution_routing import (
    DISPATCH_QUEUE,
    ExecutionTarget,
    build_execution_routing_dependencies,
    choose_execution_target_coalesced,
    execution_queue,
)
from app.worker.notebook_admission import enforce_notebook_render_admission

logger = logging.getLogger(__name__)

_redis = get_redis()
_rerender_terminal_fallback_lock = threading.Lock()

_RERENDER_TERMINAL_LUA = """
local current = redis.call('HGET', KEYS[1], 'rerender_operation_id')
if (current or '') ~= ARGV[1] then
    return 0
end
for index = 2, #ARGV, 2 do
    redis.call('HSET', KEYS[1], ARGV[index], ARGV[index + 1])
end
return 1
"""


@celery_app.task(name="publish_beat_heartbeat", ignore_result=True)
def publish_beat_heartbeat() -> None:
    """Prove that Beat scheduled and the control worker consumed a task."""
    payload = {
        "target": "notebook",
        "role": "scheduler",
        "queue": settings.CONTROL_QUEUE,
        "revision": settings.GIT_SHA,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _redis.set(settings.BEAT_HEARTBEAT_KEY, json.dumps(payload), ex=settings.BEAT_HEARTBEAT_TTL_SECONDS)


_GENERATION_COMPLETED_LUA = """
local current = redis.call('HGET', KEYS[1], 'rerender_operation_id')
if (current or '') ~= '' then
    return 0
end
for index = 1, #ARGV, 2 do
    redis.call('HSET', KEYS[1], ARGV[index], ARGV[index + 1])
end
return 1
"""

_WATCHDOG_CLAIM_LUA = """
local status = redis.call('HGET', KEYS[1], 'status') or ''
local updated_at = redis.call('HGET', KEYS[1], 'updated_at') or ''
local operation_id = redis.call('HGET', KEYS[1], 'rerender_operation_id') or ''
if status ~= ARGV[1] or updated_at ~= ARGV[2] or operation_id ~= ARGV[3] then
    return 0
end
redis.call('SET', KEYS[2], 'true', 'EX', ARGV[4])
return 1
"""


def _write_thumbnail(video_path: str, thumb_path: str) -> None:
    """Poster do card no dashboard: 1 frame em ~1.5s (depois do fade de abertura).

    Falha de thumbnail NUNCA falha o job — o card tem fallback de gradiente.
    """
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                "1.5",
                "-i",
                video_path,
                "-frames:v",
                "1",
                "-vf",
                "scale=360:-2",
                "-q:v",
                "4",
                thumb_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
    except Exception as e:  # noqa: BLE001 — best-effort por design
        logger.warning(f"Thumbnail nao gerado para {video_path}: {e}")


def _read_json_file(path: Path):
    """Read JSON tolerating legacy non-UTF-8 files (older worker wrote cp1252)."""
    raw = path.read_bytes()
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return json.loads(raw.decode("utf-8", errors="replace"))


def _update_job(
    job_id: str,
    status: str,
    step: str | None = None,
    progress: float = 0.0,
    error: str | None = None,
    detail: str | None = None,
):
    now_iso = datetime.now(timezone.utc).isoformat()
    data = {
        "status": status,
        "current_step": step or "",
        "progress": str(progress),
        "error": error or "",
        "detail": detail or "",
        # Heartbeat do watchdog: time limits do Celery sao no-op no pool solo
        # (Windows); um job sem update ha mais que o limiar do step esta travado.
        "updated_at": now_iso,
    }
    key = f"job:{job_id}"
    # Telemetria: primeiro timestamp de cada etapa (consolidado em duracao no finalize)
    if step and not _redis_hget(key, f"t:{step}"):
        data[f"t:{step}"] = now_iso
    _redis.hset(key, mapping=data)
    _persist_dispatch_worker_heartbeat(job_id, status)


def _persist_dispatch_worker_heartbeat(job_id: str, status: str) -> None:
    """Best-effort SQL heartbeat for claimed work, independent of Redis retention."""
    try:
        parsed_job_id = uuid.UUID(job_id)
    except (TypeError, ValueError):
        return
    kind = "rerender" if status == "rendering" else "generation"

    async def _persist() -> None:
        from sqlalchemy import update

        from app.db.engine import worker_session as async_session
        from app.db.models import JobDispatch

        async with async_session() as session:
            await session.execute(
                update(JobDispatch)
                .where(
                    JobDispatch.job_id == parsed_job_id,
                    JobDispatch.kind == kind,
                    JobDispatch.state == "claimed",
                    JobDispatch.claimed_at.is_not(None),
                )
                .values(worker_heartbeat_at=datetime.now(timezone.utc))
            )
            await session.commit()

    try:
        asyncio.run(_persist())
    except Exception:  # noqa: BLE001 - Redis heartbeat remains the compatibility fallback
        logger.exception("Falha ao persistir heartbeat do outbox job=%s kind=%s", job_id, kind)


def _update_rerender_terminal(
    job_id: str,
    operation_id: str | None,
    *,
    status: str,
    error: str = "",
    detail: str = "",
    broker_state: str | None = None,
) -> bool:
    """Atomically publish a rerender terminal state only for the current operation."""
    key = f"job:{job_id}"
    expected_operation_id = operation_id or ""
    mapping = {
        "status": status,
        "current_step": "",
        "progress": "1.0" if status == "completed" else "0.0",
        "error": error,
        "detail": detail,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if status != "refund_pending":
        mapping["rerender_cost"] = "0"
    if broker_state is not None:
        mapping["rerender_broker_state"] = broker_state
    arguments = [expected_operation_id]
    for field, value in mapping.items():
        arguments.extend((field, str(value)))

    evaluator = getattr(_redis, "eval", None)
    if evaluator is not None:
        return bool(evaluator(_RERENDER_TERMINAL_LUA, 1, key, *arguments))

    # Unit-test/legacy fake fallback. Production redis-py always uses the Lua path.
    with _rerender_terminal_fallback_lock:
        if (_redis_hget(key, "rerender_operation_id") or "") != expected_operation_id:
            return False
        _redis.hset(key, mapping=mapping)
        return True


def _update_generation_completed(job_id: str, *, detail: str) -> bool:
    """Atomically publish generation completion only before any rerender starts."""
    key = f"job:{job_id}"
    mapping = {
        "status": "completed",
        "current_step": "",
        "progress": "1.0",
        "error": "",
        "detail": detail,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    arguments: list[str] = []
    for field, value in mapping.items():
        arguments.extend((field, str(value)))

    evaluator = getattr(_redis, "eval", None)
    if evaluator is not None:
        return bool(evaluator(_GENERATION_COMPLETED_LUA, 1, key, *arguments))

    with _rerender_terminal_fallback_lock:
        if _redis_hget(key, "rerender_operation_id") not in {None, ""}:
            return False
        _redis.hset(key, mapping=mapping)
        return True


def _claim_stuck_watchdog_snapshot(
    job_id: str,
    *,
    status: str,
    updated_at: str,
    operation_id: str | None,
) -> bool:
    """Atomically claim the exact Redis heartbeat inspected by the watchdog."""
    key = f"job:{job_id}"
    cancel_key = f"job:{job_id}:cancelled"
    expected_operation_id = operation_id or ""
    evaluator = getattr(_redis, "eval", None)
    if evaluator is not None:
        return bool(
            evaluator(
                _WATCHDOG_CLAIM_LUA,
                2,
                key,
                cancel_key,
                status,
                updated_at,
                expected_operation_id,
                str(_CANCEL_FLAG_TTL_SECONDS),
            )
        )

    # Unit-test/legacy fake fallback. Production redis-py uses the Lua path so
    # heartbeat revalidation and cancel-flag publication remain one operation.
    with _rerender_terminal_fallback_lock:
        current = _redis.hgetall(key)
        if (
            current.get("status") != status
            or current.get("updated_at") != updated_at
            or (current.get("rerender_operation_id") or "") != expected_operation_id
        ):
            return False
        _redis_set(cancel_key, "true", ex=_CANCEL_FLAG_TTL_SECONDS)
        return True


def _redis_get(key: str) -> str | None:
    getter = getattr(_redis, "get", None)
    return getter(key) if getter else None


def _redis_set(key: str, value: str, *, ex: int | None = None) -> None:
    setter = getattr(_redis, "set", None)
    if setter:
        setter(key, value, ex=ex)


def _redis_hget(key: str, field: str) -> str | None:
    getter = getattr(_redis, "hget", None)
    if getter:
        return getter(key, field)
    return _redis.hgetall(key).get(field)


def _send_admin_alert(subject: str, message: str) -> None:
    if not settings.SMTP_HOST:
        return

    msg = MIMEText(message)
    msg["Subject"] = subject
    msg["From"] = settings.SMTP_FROM
    msg["To"] = settings.SMTP_FROM

    try:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT) as server:
            server.starttls()
            server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            server.send_message(msg)
    except Exception:
        logger.exception("Failed to send admin alert email")


def _enqueue_dead_letter(job_id: str, error: str) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()
    _redis_set(f"failed_jobs:{job_id}", timestamp)
    _send_admin_alert(
        "ClipIA - job na dead letter queue",
        f"Job {job_id} entrou na fila de revisao em {timestamp}.\n\nErro: {error}",
    )


def _refund_job_credit(job_id: str, status_value: str, error: str, cleanup_files: bool = False):
    """Persist final state and refund the original generation credit once."""
    try:
        from app.db.engine import worker_session as async_session  # NullPool: seguro com asyncio.run() por task
        from app.services.job_operations import refund_generation

        async def _refund():
            async with async_session() as session:
                applied = await refund_generation(session, job_id, status=status_value, error=error)
                if applied:
                    await session.commit()
                return applied

        applied = asyncio.run(_refund())
        if not applied:
            return False
        if cleanup_files:
            cleanup_job_dir(job_id)
            remove_path(get_output_dir() / f"{job_id}.mp4")
            remove_path(get_output_dir() / f"{job_id}.jpg")
        _update_job(job_id, status_value, error=error, detail=error)
        logger.info("Refunded generation credit for %s job %s", status_value, job_id)
        return True
    except Exception as e:
        logger.error("Failed to refund credit for job %s: %s", job_id, e)
        # Sem isto a falha era 100% silenciosa: o job ja esta "failed" no Redis, o
        # watchdog pula jobs nao-ativos e o refund nunca seria re-tentado.
        _send_admin_alert(
            "ClipIA - refund requer reconciliacao",
            f"Job {job_id}: refund da geracao falhou ({e}). Investigar job/outbox; "
            "nao ajustar saldo manualmente sem confirmar o estado idempotente.",
        )
        return False


def _fail_job(job_id: str, error: str):
    """Mark job as failed, refund, and enqueue for review."""
    # logger.error (nao .exception): _fail_job tambem e chamado fora de except block
    # (watchdog) e .exception ali anexaria um traceback vazio/enganoso.
    logger.error("Job %s failed: %s", job_id, error)
    _refund_job_credit(job_id, "failed", error)
    _enqueue_dead_letter(job_id, error)


def _refund_rerender_cost(job_id: str) -> bool:
    """Refund a claimed legacy rerender and clear Redis only after the DB commit."""
    try:
        from app.db.engine import worker_session as async_session
        from app.services.job_operations import refund_legacy_rerender

        async def _refund() -> int:
            async with async_session() as session:
                refunded_cost = await refund_legacy_rerender(session, job_id)
                if refunded_cost:
                    await session.commit()
                return refunded_cost

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("legacy rerender refund cannot run inside an active event loop")
        refunded_cost = asyncio.run(_refund())
        if refunded_cost:
            _redis.hset(f"job:{job_id}", mapping={"rerender_cost": 0})
            logger.info("Refunded %d legacy rerender credit(s) for job %s", refunded_cost, job_id)
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to refund legacy rerender cost for job %s: %s", job_id, e)
        _send_admin_alert(
            "ClipIA - refund de re-render requer reconciliacao",
            f"Job {job_id}: refund legado falhou ({e}). Reconciliar DB e marcador Redis; "
            "nao ajustar saldo manualmente sem confirmar o estado idempotente.",
        )
        return False


def _claim_rerender_operation(
    job_id: str,
    operation_id: str | None,
    dispatch_id: str | None = None,
    task_id: str | None = None,
) -> bool:
    from app.db.engine import worker_session as async_session
    from app.services.dispatch_outbox import claim_rerender_dispatch
    from app.services.job_operations import claim_legacy_rerender, claim_rerender

    try:
        parsed_operation_id = uuid.UUID(operation_id) if operation_id is not None else None
        parsed_dispatch_id = uuid.UUID(dispatch_id) if dispatch_id is not None else None
    except (TypeError, ValueError):
        return False

    async def _claim() -> bool:
        async with async_session() as session:
            if parsed_operation_id is None:
                raw_cost = _redis_hget(f"job:{job_id}", "rerender_cost")
                try:
                    legacy_cost = int(float(raw_cost)) if raw_cost else 0
                except (TypeError, ValueError):
                    legacy_cost = 0
                claimed = await claim_legacy_rerender(
                    session,
                    job_id,
                    cost=legacy_cost,
                    task_id=task_id or "",
                )
            elif parsed_dispatch_id is not None and task_id is not None:
                claimed = await claim_rerender_dispatch(
                    session,
                    job_id,
                    parsed_operation_id,
                    parsed_dispatch_id,
                    task_id=task_id,
                )
            else:
                claimed = await claim_rerender(session, job_id, parsed_operation_id)
            if claimed:
                await session.commit()
            return claimed

    return asyncio.run(_claim())


def _mark_generation_worker_started(
    job_id: str,
    dispatch_id: str | None = None,
    task_id: str | None = None,
) -> bool:
    """Backfill the dispatch marker once the broker message is demonstrably executing."""
    from app.db.engine import worker_session as async_session
    from app.services.dispatch_outbox import claim_generation_dispatch
    from app.services.job_operations import claim_generation_worker_start

    try:
        parsed_dispatch_id = uuid.UUID(dispatch_id) if dispatch_id is not None else None
    except (TypeError, ValueError):
        return False

    async def _mark() -> bool:
        async with async_session() as session:
            if parsed_dispatch_id is not None and task_id is not None:
                allowed = await claim_generation_dispatch(
                    session,
                    job_id,
                    parsed_dispatch_id,
                    task_id=task_id,
                )
            else:
                allowed = await claim_generation_worker_start(session, job_id)
            if allowed:
                await session.commit()
            return allowed

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        # Celery executes this sync task without an event loop. Tests and
        # embedders can invoke it from one, where asyncio.run is unavailable;
        # that is a marker-write failure, not proof that the accepted broker
        # message was refunded. Continue and let reconciliation backfill it.
        logger.warning("Self-heal sync adiado dentro de event loop ativo job=%s", job_id)
        return parsed_dispatch_id is None

    try:
        return asyncio.run(_mark())
    except Exception:  # noqa: BLE001 - accepted work must continue; reconciler is the fallback
        logger.critical("Falha ao autocurar generation_dispatched_at job=%s", job_id, exc_info=True)
        return parsed_dispatch_id is None


def _persisted_rendered_revision(job_id: str) -> int | None:
    state_path = get_job_dir(job_id) / "editor_state.json"
    try:
        state = _read_json_file(state_path) if state_path.exists() else {}
        composition = state.get("composition", {}) if isinstance(state, dict) else {}
        revision = composition.get("renderedRevision") if isinstance(composition, dict) else None
        return revision if type(revision) is int and revision >= 0 else None
    except Exception:  # noqa: BLE001 - revision history must not reinterpret corrupt state
        logger.warning("Ignoring invalid persisted render revision job=%s", job_id, exc_info=True)
        return None


def _prune_revision_archives(archive_dir: Path, *, keep: int = 5) -> None:
    revisions: list[tuple[int, Path]] = []
    for candidate in archive_dir.glob("revision-*.mp4"):
        try:
            revision = int(candidate.stem.removeprefix("revision-"))
        except ValueError:
            continue
        if revision >= 0:
            revisions.append((revision, candidate))
    for _, stale_path in sorted(revisions)[:-keep]:
        stale_path.unlink(missing_ok=True)


def _publish_rerender_operation(
    job_id: str,
    operation_id: str | None,
    output_path: str,
    *,
    engine: str,
    duration: float,
) -> str | None:
    from app.db.engine import worker_session as async_session
    from app.services.job_operations import complete_locked_rerender, lock_rerender_for_publication

    try:
        parsed_operation_id = uuid.UUID(operation_id) if operation_id is not None else None
    except (TypeError, ValueError):
        return None

    output_dir = get_output_dir()
    operation_suffix = operation_id or "legacy"
    prepared_video = output_dir / f".{job_id}.{operation_suffix}.prepared.mp4"
    prepared_thumbnail = output_dir / f".{job_id}.{operation_suffix}.prepared.jpg"
    canonical_video = output_dir / f"{job_id}.mp4"
    canonical_thumbnail = output_dir / f"{job_id}.jpg"
    backup_video = output_dir / f".{job_id}.{operation_suffix}.backup.mp4"
    backup_thumbnail = output_dir / f".{job_id}.{operation_suffix}.backup.jpg"
    previous_revision = _persisted_rendered_revision(job_id)
    archive_dir = output_dir / "revisions" / job_id
    archive_video = archive_dir / f"revision-{previous_revision}.mp4" if previous_revision is not None else None
    archive_temp = (
        archive_dir / f".revision-{previous_revision}.{operation_suffix}.part"
        if previous_revision is not None
        else None
    )
    final_src: str | None = None

    async def _publish() -> str | None:
        async with async_session() as session:
            job = await lock_rerender_for_publication(session, job_id, parsed_operation_id)
            if job is None:
                return None

            telemetry = dict(job.telemetry or {})
            rerenders = list(telemetry.get("rerenders") or [])[-9:]
            rerenders.append(
                {
                    "engine": engine,
                    "duration_seconds": duration,
                    "at": datetime.now(timezone.utc).isoformat(),
                }
            )
            telemetry["rerenders"] = rerenders
            job.telemetry = telemetry
            if not await complete_locked_rerender(session, job, parsed_operation_id):
                return None

            video_published = False
            thumbnail_published = False
            try:
                if canonical_video.exists():
                    if archive_video is not None and archive_temp is not None and not archive_video.exists():
                        archive_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(canonical_video, archive_temp)
                        archive_temp.replace(archive_video)
                    canonical_video.replace(backup_video)
                prepared_video.replace(canonical_video)
                video_published = True
                if prepared_thumbnail.exists():
                    if canonical_thumbnail.exists():
                        canonical_thumbnail.replace(backup_thumbnail)
                    prepared_thumbnail.replace(canonical_thumbnail)
                    thumbnail_published = True
                await session.commit()
                if archive_video is not None:
                    try:
                        _prune_revision_archives(archive_dir)
                    except OSError:
                        logger.warning("Could not prune render revisions job=%s", job_id, exc_info=True)
            except Exception:
                await session.rollback()
                if video_published:
                    canonical_video.unlink(missing_ok=True)
                if backup_video.exists():
                    backup_video.replace(canonical_video)
                if thumbnail_published:
                    canonical_thumbnail.unlink(missing_ok=True)
                if backup_thumbnail.exists():
                    backup_thumbnail.replace(canonical_thumbnail)
                raise
            backup_video.unlink(missing_ok=True)
            backup_thumbnail.unlink(missing_ok=True)
            return str(canonical_video)

    try:
        final_src = append_outro(output_path)
        shutil.copy2(final_src, prepared_video)
        _write_thumbnail(str(prepared_video), str(prepared_thumbnail))
        return asyncio.run(_publish())
    finally:
        if final_src is not None and final_src != output_path:
            Path(final_src).unlink(missing_ok=True)
        prepared_video.unlink(missing_ok=True)
        prepared_thumbnail.unlink(missing_ok=True)
        backup_video.unlink(missing_ok=True)
        backup_thumbnail.unlink(missing_ok=True)
        if archive_temp is not None:
            archive_temp.unlink(missing_ok=True)


def _refund_rerender_operation(job_id: str, operation_id: str | None) -> bool:
    if operation_id is None:
        return _refund_rerender_cost(job_id)

    from app.db.engine import worker_session as async_session
    from app.services.job_operations import refund_rerender

    try:
        parsed_operation_id = uuid.UUID(operation_id)
    except (TypeError, ValueError):
        return False

    async def _refund() -> bool:
        async with async_session() as session:
            refunded = await refund_rerender(session, job_id, parsed_operation_id)
            if refunded:
                await session.commit()
            return refunded

    try:
        return asyncio.run(_refund())
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to refund rerender operation for job %s: %s", job_id, exc)
        _send_admin_alert(
            "ClipIA - refund de re-render requer reconciliacao",
            f"Job {job_id}, operacao {operation_id}: refund DB falhou ({exc}). Investigar outbox/operacao; "
            "nao ajustar saldo manualmente sem confirmar o estado idempotente.",
        )
        return False


def _is_cancelled(job_id: str) -> bool:
    return _redis_get(f"job:{job_id}:cancelled") == "true"


def _cancel_job(job_id: str, detail: str = "Processamento cancelado pelo usuario.") -> None:
    logger.info("Job %s cancelled", job_id)
    _refund_job_credit(job_id, "cancelled", detail, cleanup_files=True)


def _check_cancelled(job_id: str) -> bool:
    if _is_cancelled(job_id):
        _cancel_job(job_id)
        return True
    return False


def _retry_or_fail(self, job_id: str, exc: Exception, message: str, countdowns: list[int]):
    attempt = int(getattr(getattr(self, "request", None), "retries", 0))
    if attempt < len(countdowns):
        countdown = countdowns[attempt]
        _update_job(job_id, "processing", progress=0.0, detail=f"{message} Tentando novamente em {countdown}s.")
        raise self.retry(exc=exc, countdown=countdown, max_retries=len(countdowns))
    _fail_job(job_id, message)
    raise exc


def _handle_soft_timeout(job_id: str, task_name: str):
    message = "Video demorou demais para gerar. Tente novamente."
    logger.error("Task %s exceeded soft time limit for job %s", task_name, job_id)
    _refund_job_credit(job_id, "failed", message)
    _enqueue_dead_letter(job_id, f"{task_name} soft timeout")


@celery_app.task(name="generate_images", bind=True, soft_time_limit=180, time_limit=210)
def task_generate_images(self, data: dict, job_id: str, template_id: str) -> dict:
    try:
        if _check_cancelled(job_id):
            return data

        template = get_template(template_id)
        if template.media.source != "ai_image":
            logger.info("Job %s: template %s nao usa ai_image, skip", job_id, template_id)
            return data

        script = data.get("script")
        if not script:
            script_path = get_job_dir(job_id) / "script.json"
            script = _read_json_file(script_path)

        scenes = script.get("scenes", [])
        if not scenes:
            raise ValueError("Script sem cenas")

        _update_job(
            job_id,
            "processing",
            "generating_images",
            0.15,
            detail=f"Gerando {len(scenes)} imagens...",
        )

        quality = settings.GPT_IMAGE_QUALITY or template.media.image_quality
        provider = OpenAIImageProvider(
            quality=quality,
            size=template.media.image_size,
        )

        job_img_dir = get_job_dir(job_id) / "images"
        job_img_dir.mkdir(exist_ok=True, parents=True)

        image_paths: list[str] = []
        for i, scene in enumerate(scenes):
            if _check_cancelled(job_id):
                return data
            hint = scene.get("visual_hint", "").strip()
            if not hint:
                raise ValueError(f"cena {i + 1} sem visual_hint")

            full_prompt = f"{hint}, {template.media.style_suffix}"
            out_path = job_img_dir / f"scene_{i + 1}.png"
            provider.generate(full_prompt, out_path)

            image_paths.append(str(out_path))
            progress = 0.15 + (0.15 * (i + 1) / len(scenes))
            _update_job(
                job_id,
                "processing",
                "generating_images",
                progress,
                detail=f"Imagem {i + 1}/{len(scenes)} OK",
            )

        data["image_paths"] = image_paths
        return data

    except SoftTimeLimitExceeded:
        _handle_soft_timeout(job_id, "generate_images")
        raise
    except ModerationBlockedError as e:
        _fail_job(job_id, f"Conteudo bloqueado pela moderacao: {e}")
        raise
    except Exception as e:
        _fail_job(job_id, f"Falha ao gerar imagens: {e}")
        raise


@celery_app.task(name="generate_videos", bind=True, soft_time_limit=720, time_limit=780)
def task_generate_videos(self, data: dict, job_id: str, template_id: str) -> dict:
    try:
        if _check_cancelled(job_id):
            return data

        template = get_template(template_id)
        if template.media.source != "ai_video":
            return data

        script = data.get("script") or _read_json_file(get_job_dir(job_id) / "script.json")
        scenes = script.get("scenes", [])
        if not scenes:
            raise ValueError("Script sem cenas")

        _update_job(job_id, "processing", "generating_videos", 0.15, detail=f"Gerando {len(scenes)} clipes IA...")

        suffix = template.media.style_suffix
        prompts = []
        for i, scene in enumerate(scenes):
            hint = scene.get("visual_hint", "").strip()
            if not hint:
                raise ValueError(f"cena {i + 1} sem visual_hint")
            prompts.append(f"{hint}, {suffix}" if suffix else hint)

        from app.services.video_gen_provider import VideoGenCancelled, generate_scenes

        videos_dir = get_job_dir(job_id) / "videos"
        try:
            paths = asyncio.run(generate_scenes(prompts, str(videos_dir), cancelled=lambda: _is_cancelled(job_id)))
        except VideoGenCancelled:
            # Cancelou no meio dos 6-10 min de polls: estado cancelled + refund
            # (idempotente) — antes disso o job completava e COBRAVA mesmo cancelado.
            _cancel_job(job_id)
            return data
        data["video_paths"] = paths
        _update_job(job_id, "processing", "generating_videos", 0.30, detail=f"{len(paths)} clipes IA prontos.")
        return data

    except SoftTimeLimitExceeded:
        _handle_soft_timeout(job_id, "generate_videos")
        raise
    except Exception as e:
        _fail_job(job_id, f"Falha ao gerar videos IA: {e}")
        raise


def dispatch_pipeline(
    job_id: str,
    topic: str,
    style: str,
    duration_target: int,
    template_id: str = "stock_narration",
    voice_provider: str = "edge",
    voice_config: dict | None = None,
    trend_context: str | None = None,
    narration_mode: str = "single",
    sfx_enabled: bool | None = None,
    music_enabled: bool | None = None,
    custom_script: bool = False,
    dispatch_id: str | None = None,
    task_id: str | None = None,
    execution_target: ExecutionTarget = "notebook",
):
    from celery import chain

    _redis.hset(
        f"job:{job_id}",
        mapping={
            "status": "queued",
            "current_step": "",
            "progress": "0",
            "error": "",
            "detail": "",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "template_id": template_id,
            "voice_provider": voice_provider,
            "narration_mode": narration_mode,
        },
    )
    # Store voice config in Redis for the worker to pick up
    if voice_config:
        _redis.hset(f"job:{job_id}", mapping={"voice_config": json.dumps(voice_config)})
    flags: dict[str, str] = {}
    if sfx_enabled is not None:
        flags["sfx_enabled"] = "1" if sfx_enabled else "0"
    if music_enabled is not None:
        flags["music_enabled"] = "1" if music_enabled else "0"
    if custom_script:
        flags["custom_script"] = "1"
    if flags:
        _redis.hset(f"job:{job_id}", mapping=flags)

    render_queue = execution_queue(execution_target, settings)
    first_task = task_generate_script.s(
        job_id,
        topic,
        style,
        duration_target,
        template_id,
        trend_context,
        dispatch_id,
        task_id,
    ).set(queue=render_queue)
    if task_id is not None:
        first_task = first_task.set(task_id=task_id, queue=render_queue)
    pipeline = chain(
        first_task,
        task_generate_images.s(job_id, template_id).set(queue=render_queue),
        task_generate_videos.s(job_id, template_id).set(queue=render_queue),
        task_synthesize_audio.s(job_id, template_id).set(queue=render_queue),
        task_transcribe_audio.s(job_id).set(queue=render_queue),
        task_fetch_media.s(job_id, template_id).set(queue=render_queue),
        task_compose_video.s(job_id, template_id).set(queue=render_queue),
        task_finalize.s(job_id).set(queue=render_queue),
    )
    pipeline.apply_async()


def _send_job_dispatch_message(dispatch, *, task_id: str) -> None:
    """Publish one outbox row using only its frozen payload and identifiers."""
    payload = dict(dispatch.payload or {})
    job_id = str(dispatch.job_id)
    if dispatch.kind == "generation":
        topic = payload.get("topic")
        style = payload.get("style")
        duration_target = payload.get("duration_target")
        if not isinstance(topic, str) or not isinstance(style, str) or not isinstance(duration_target, int):
            raise ValueError("invalid frozen generation dispatch payload")
        dispatch_pipeline(
            job_id,
            topic,
            style,
            duration_target,
            template_id=payload.get("template_id") or "stock_narration",
            voice_provider=payload.get("voice_provider") or "edge",
            voice_config=payload.get("voice_config"),
            trend_context=payload.get("trend_context"),
            narration_mode=payload.get("narration_mode") or "single",
            sfx_enabled=payload.get("sfx_enabled"),
            music_enabled=payload.get("music_enabled"),
            custom_script=bool(payload.get("custom_script")),
            dispatch_id=str(dispatch.id),
            task_id=task_id,
            execution_target=dispatch.execution_target,
        )
        return
    if dispatch.kind == "rerender":
        _redis.delete(f"job:{job_id}:cancelled")
        _redis.hset(
            f"job:{job_id}",
            mapping={
                "status": "rendering",
                "progress": "0",
                "current_step": "queued",
                "detail": "Re-render enfileirado...",
                "rerender_cost": str(dispatch.debited_credits),
                "rerender_operation_id": str(dispatch.operation_id),
                "rerender_broker_state": "attempting",
            },
        )
        task_rerender_video.apply_async(
            args=(job_id, str(dispatch.operation_id), str(dispatch.id), task_id),
            task_id=task_id,
            queue=execution_queue(dispatch.execution_target, settings),
        )
        return
    raise ValueError(f"unsupported dispatch kind: {dispatch.kind}")


def _mirror_dispatch_accepted(dispatch) -> None:
    """Mirror broker acceptance for the UI; SQL remains the durable authority."""
    accepted_at = datetime.now(timezone.utc).isoformat()
    job_id = str(dispatch.job_id)
    if dispatch.kind == "generation":
        mapping = {
            "generation_broker_accepted_at": accepted_at,
            "generation_broker_state": "accepted",
        }
    elif dispatch.kind == "rerender":
        mapping = {
            "rerender_broker_accepted_at": accepted_at,
            "rerender_broker_accepted_operation_id": str(dispatch.operation_id),
            "rerender_broker_state": "accepted",
        }
    else:
        return
    try:
        _redis.hset(f"job:{job_id}", mapping=mapping)
    except Exception:  # noqa: BLE001 - the SQL outbox is authoritative
        logger.critical(
            "Falha ao espelhar aceite do broker no Redis dispatch=%s job=%s",
            dispatch.id,
            job_id,
            exc_info=True,
        )


async def _publish_job_dispatch_async(
    dispatch_id: uuid.UUID,
    *,
    routing=None,
    execution_target: ExecutionTarget | None = None,
) -> dict[str, str]:
    """Route and publish one durable row outside the HTTP request lifecycle."""
    from app.db.engine import worker_session as async_session
    from app.db.models import JobDispatch
    from app.services.dispatch_outbox import publish_dispatch
    from app.services.job_operations import mark_generation_dispatched, mark_rerender_dispatched

    async with async_session() as session:
        dispatch = await session.get(JobDispatch, dispatch_id)
        if dispatch is None:
            return {"dispatch_id": str(dispatch_id), "outcome": "missing"}

        outcome = await publish_dispatch(
            session,
            dispatch_id,
            send=_send_job_dispatch_message,
            routing=routing or build_execution_routing_dependencies(_redis, settings),
            execution_target=execution_target,
        )
        refreshed = await session.get(JobDispatch, dispatch_id, populate_existing=True)
        if refreshed is not None and outcome == "published":
            _mirror_dispatch_accepted(refreshed)
        if refreshed is not None and outcome in {"published", "claimed"}:
            if refreshed.kind == "generation":
                await mark_generation_dispatched(session, refreshed.job_id)
            elif refreshed.kind == "rerender":
                await mark_rerender_dispatched(session, refreshed.job_id, refreshed.operation_id)
            await session.commit()

        return {"dispatch_id": str(dispatch_id), "outcome": outcome}


async def _publish_pending_job_dispatches_async(
    trigger_dispatch_id: uuid.UUID,
    *,
    routing=None,
    batch_limit: int = 100,
) -> dict[str, str | int | None]:
    """Route one burst once, then publish every currently pending outbox row.

    Per-dispatch kick messages remain the lossless notification mechanism. The
    first consumer drains the whole burst; later kicks are cheap no-ops. A
    revision-scoped Redis decision also covers rows arriving while WoL waits.
    """
    from sqlalchemy import or_, select

    from app.db.engine import worker_session as async_session
    from app.db.models import JobDispatch

    if batch_limit < 1:
        raise ValueError("dispatch batch limit must be positive")
    routing = routing or build_execution_routing_dependencies(_redis, settings)
    now = datetime.now(timezone.utc)
    eligible = (
        JobDispatch.state == "pending",
        JobDispatch.published_at.is_(None),
        JobDispatch.claimed_at.is_(None),
        or_(
            JobDispatch.publisher_lease_until.is_(None),
            JobDispatch.publisher_lease_until <= now,
        ),
        or_(JobDispatch.last_error.is_(None), ~JobDispatch.last_error.like("send_failed:%")),
    )

    async with async_session() as discovery:
        trigger = await discovery.get(JobDispatch, trigger_dispatch_id)
        if trigger is None:
            return {"dispatch_id": str(trigger_dispatch_id), "outcome": "missing", "published": 0}
        targetless_id = await discovery.scalar(
            select(JobDispatch.id).where(*eligible, JobDispatch.execution_target.is_(None)).limit(1)
        )

    shared_target: ExecutionTarget | None = None
    if targetless_id is not None:
        shared_target = await asyncio.to_thread(choose_execution_target_coalesced, routing)

    # Re-scan after the bounded WoL cycle so rows created during the wait join
    # this same decision instead of starting a second 180-second cycle.
    async with async_session() as discovery:
        candidate_ids = list(
            (
                await discovery.scalars(
                    select(JobDispatch.id)
                    .where(*eligible)
                    .order_by(JobDispatch.created_at, JobDispatch.id)
                    .limit(batch_limit)
                )
            ).all()
        )

    trigger_outcome: str | None = None
    published = 0
    for dispatch_id in candidate_ids:
        try:
            result = await _publish_job_dispatch_async(
                dispatch_id,
                routing=routing,
                execution_target=shared_target,
            )
        except Exception:  # noqa: BLE001 - one ambiguous row must not strand the rest of the burst
            logger.exception("Falha ao publicar dispatch em lote id=%s", dispatch_id)
            if dispatch_id == trigger_dispatch_id:
                trigger_outcome = "error"
            continue
        outcome = result["outcome"]
        if outcome == "published":
            published += 1
        if dispatch_id == trigger_dispatch_id:
            trigger_outcome = outcome

    if trigger_outcome is None:
        async with async_session() as verification:
            trigger = await verification.get(JobDispatch, trigger_dispatch_id)
            if trigger is None:
                trigger_outcome = "missing"
            elif trigger.claimed_at is not None:
                trigger_outcome = "claimed"
            elif trigger.published_at is not None:
                trigger_outcome = "published"
            elif trigger.state == "cancelled":
                trigger_outcome = "cancelled"
            elif (trigger.last_error or "").startswith("send_failed:"):
                trigger_outcome = "send_failed"
            else:
                trigger_outcome = "busy"

    async with async_session() as continuation:
        next_dispatch_id = await continuation.scalar(
            select(JobDispatch.id)
            .where(*eligible, JobDispatch.id.not_in(candidate_ids))
            .order_by(JobDispatch.created_at, JobDispatch.id)
            .limit(1)
        )

    return {
        "dispatch_id": str(trigger_dispatch_id),
        "outcome": trigger_outcome,
        "published": published,
        "next_dispatch_id": str(next_dispatch_id) if next_dispatch_id is not None else None,
    }


async def _cleanup_old_jobs_async() -> dict[str, int]:
    from sqlalchemy import select

    from app.db.engine import worker_session as async_session  # NullPool: seguro com asyncio.run() por task
    from app.db.models import Job

    now = datetime.now(timezone.utc)
    failed_cutoff = now - timedelta(days=7)

    total_reclaimed = 0
    removed_jobs = 0
    removed_outputs = 0

    async with async_session() as session:
        result = await session.execute(
            select(Job).where(
                # "error" = rerender/export que falhou; sem ele aqui os arquivos ficavam orfaos p/ sempre
                (Job.status.in_(("failed", "error"))) & (Job.created_at <= failed_cutoff)
            )
        )
        jobs = result.scalars().all()

        for job in jobs:
            job_dir = settings.STORAGE_DIR / "jobs" / str(job.id)
            output_path = settings.STORAGE_DIR / "output" / f"{job.id}.mp4"
            if output_path.exists():
                removed_outputs += 1
            total_reclaimed += remove_path(job_dir)
            total_reclaimed += remove_path(output_path)
            if job.video_url is not None:
                job.video_url = None
            removed_jobs += 1

        await session.commit()

    logger.info(
        "cleanup_old_jobs removed %s jobs and reclaimed %.2f GB",
        removed_jobs,
        bytes_to_gb(total_reclaimed),
    )
    return {"removed_jobs": removed_jobs, "removed_outputs": removed_outputs, "reclaimed_bytes": total_reclaimed}


async def _cleanup_orphan_files_async() -> dict[str, int]:
    from sqlalchemy import select

    from app.db.engine import worker_session as async_session  # NullPool: seguro com asyncio.run() por task
    from app.db.models import Job

    total_reclaimed = 0
    removed_dirs = 0
    removed_outputs = 0

    jobs_dir = settings.STORAGE_DIR / "jobs"
    output_dir = settings.STORAGE_DIR / "output"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    async with async_session() as session:
        result = await session.execute(select(Job.id))
        job_ids = {str(job_id) for job_id in result.scalars().all()}

    for entry in jobs_dir.iterdir():
        if entry.is_dir() and entry.name not in job_ids:
            total_reclaimed += remove_path(entry)
            removed_dirs += 1

    for entry in output_dir.glob("*.mp4"):
        if entry.stem not in job_ids:
            total_reclaimed += remove_path(entry)
            removed_outputs += 1

    logger.info(
        "cleanup_orphan_files removed %s dirs and %s outputs, reclaimed %.2f GB",
        removed_dirs,
        removed_outputs,
        bytes_to_gb(total_reclaimed),
    )
    return {"removed_dirs": removed_dirs, "removed_outputs": removed_outputs, "reclaimed_bytes": total_reclaimed}


ORPHAN_QUEUED_CUTOFF_HOURS = 6
ORPHAN_QUEUED_ERROR = f"Job órfão: chain aparentemente abandonada (sem progresso há >{ORPHAN_QUEUED_CUTOFF_HOURS}h)"
UNDISPATCHED_OPERATION_ERROR = "Operacao antiga sem evidencia de dispatch; credito estornado pelo reconciliador."
_CANCEL_FLAG_TTL_SECONDS = 24 * 60 * 60


def _redis_has_dispatch_evidence(
    data: dict[str, str],
    *,
    operation_id: uuid.UUID | None,
    operation_started_at: datetime | None,
) -> bool:
    """Accept only explicit broker acknowledgement or a fresh compatible worker heartbeat."""
    accepted_at_key = "generation_broker_accepted_at" if operation_id is None else "rerender_broker_accepted_at"
    accepted_at = data.get(accepted_at_key)
    accepted_operation_id = data.get("rerender_broker_accepted_operation_id") or None
    if accepted_at and (operation_id is None or accepted_operation_id == str(operation_id)):
        try:
            accepted_at_dt = datetime.fromisoformat(accepted_at)
        except (TypeError, ValueError):
            pass
        else:
            if accepted_at_dt.tzinfo is None:
                accepted_at_dt = accepted_at_dt.replace(tzinfo=timezone.utc)
            accepted_after_start = operation_started_at is None
            if operation_started_at is not None:
                accepted_start = operation_started_at
                if accepted_start.tzinfo is None:
                    accepted_start = accepted_start.replace(tzinfo=timezone.utc)
                accepted_after_start = accepted_at_dt >= accepted_start
            if accepted_after_start:
                return True

    heartbeat = data.get("updated_at")
    if not heartbeat:
        return False
    try:
        heartbeat_at = datetime.fromisoformat(heartbeat)
    except (TypeError, ValueError):
        return False
    if heartbeat_at.tzinfo is None:
        heartbeat_at = heartbeat_at.replace(tzinfo=timezone.utc)
    if operation_started_at is not None:
        if operation_started_at.tzinfo is None:
            operation_started_at = operation_started_at.replace(tzinfo=timezone.utc)
        if heartbeat_at < operation_started_at:
            return False
    redis_operation_id = data.get("rerender_operation_id") or None
    if operation_id is None:
        return redis_operation_id is None and data.get("status") in {"processing", "completed"}
    return redis_operation_id == str(operation_id) and data.get("status") in {"rendering", "completed"}


def _redis_has_ambiguous_dispatch_attempt(data: dict[str, str], *, operation_id: uuid.UUID | None) -> bool:
    """A pre-broker intent without acceptance/rejection is unsafe to auto-refund."""
    if operation_id is None:
        return data.get("generation_broker_state") == "attempting"
    return data.get("rerender_broker_state") == "attempting" and data.get("rerender_operation_id") == str(operation_id)


def _has_live_post_claim_worker_heartbeat(data: dict[str, str], dispatch, *, now: datetime) -> bool:
    """Accept a recent Redis or SQL heartbeat newer than this exact claim."""
    stale_cutoff = now - timedelta(minutes=35)
    durable_heartbeat = dispatch.worker_heartbeat_at
    claimed_at = dispatch.claimed_at
    if durable_heartbeat is not None and claimed_at is not None:
        if durable_heartbeat.tzinfo is None:
            durable_heartbeat = durable_heartbeat.replace(tzinfo=timezone.utc)
        if claimed_at.tzinfo is None:
            claimed_at = claimed_at.replace(tzinfo=timezone.utc)
        if durable_heartbeat >= claimed_at and durable_heartbeat >= stale_cutoff:
            return True

    heartbeat = data.get("updated_at")
    if not heartbeat or claimed_at is None:
        return False
    try:
        heartbeat_at = datetime.fromisoformat(heartbeat)
    except (TypeError, ValueError):
        return False
    if heartbeat_at.tzinfo is None:
        heartbeat_at = heartbeat_at.replace(tzinfo=timezone.utc)
    if claimed_at.tzinfo is None:
        claimed_at = claimed_at.replace(tzinfo=timezone.utc)
    if heartbeat_at < claimed_at or heartbeat_at < stale_cutoff:
        return False
    if dispatch.kind == "generation":
        return not data.get("rerender_operation_id") and data.get("status") in {"processing", "completed"}
    return data.get("rerender_operation_id") == str(dispatch.operation_id) and data.get("status") in {
        "rendering",
        "completed",
    }


async def _reconcile_payment_checkout_dispatches_async() -> dict[str, int]:
    from app.db.engine import worker_session
    from app.payments.checkout_outbox import reconcile_checkout_dispatches

    return await reconcile_checkout_dispatches(worker_session)


async def _dispatch_meta_conversions_async() -> dict[str, int]:
    from app.db.engine import worker_session
    from app.marketing.meta_capi import dispatch_pending_meta_conversions

    async with worker_session() as session:
        return await dispatch_pending_meta_conversions(session)


async def _reconcile_undispatched_job_operations_async() -> dict[str, int]:
    """Replay durable outbox rows, then close legacy pre-outbox operations."""
    from sqlalchemy import or_, select

    from app.db.engine import worker_session as async_session
    from app.db.models import Job, JobDispatch
    from app.services.dispatch_outbox import publish_dispatch
    from app.services.job_operations import (
        mark_generation_dispatched,
        mark_rerender_dispatched,
        refund_generation,
        refund_rerender,
    )

    counts = {
        "generation_backfilled": 0,
        "generation_refunded": 0,
        "generation_ambiguous": 0,
        "rerender_backfilled": 0,
        "rerender_refunded": 0,
        "rerender_ambiguous": 0,
        "cancel_flags_removed": 0,
        "cancel_flags_ttl_applied": 0,
        "dispatch_generation_published": 0,
        "dispatch_generation_refunded": 0,
        "dispatch_rerender_published": 0,
        "dispatch_rerender_refunded": 0,
    }
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=ORPHAN_QUEUED_CUTOFF_HOURS)
    retry_cutoff = now - timedelta(minutes=5)
    routing = build_execution_routing_dependencies(_redis, settings)
    due_predicates = (
        JobDispatch.state.in_({"pending", "published"}),
        JobDispatch.claimed_at.is_(None),
        or_(
            JobDispatch.last_error.like("send_failed:%"),
            JobDispatch.last_attempt_at <= retry_cutoff,
            (JobDispatch.last_attempt_at.is_(None) & (JobDispatch.created_at <= retry_cutoff)),
        ),
    )
    # Discover without holding a session while the shared WoL cycle waits.
    async with async_session() as discovery:
        targetless_due = await discovery.scalar(
            select(JobDispatch.id)
            .where(
                *due_predicates,
                JobDispatch.execution_target.is_(None),
                or_(JobDispatch.last_error.is_(None), ~JobDispatch.last_error.like("send_failed:%")),
            )
            .limit(1)
        )
    shared_target: ExecutionTarget | None = None
    if targetless_due is not None:
        shared_target = await asyncio.to_thread(choose_execution_target_coalesced, routing)

    reconcile_again = False
    async with async_session() as session:
        dispatch_result = await session.execute(
            select(JobDispatch).where(*due_predicates).order_by(JobDispatch.created_at, JobDispatch.id).limit(100)
        )
        for pending_dispatch in dispatch_result.scalars().all():
            if (pending_dispatch.last_error or "").startswith("send_failed:"):
                cleanup_generation = False
                if pending_dispatch.kind == "generation":
                    terminalized = await refund_generation(
                        session,
                        pending_dispatch.job_id,
                        status="failed",
                        error=UNDISPATCHED_OPERATION_ERROR,
                        outbox_dispatch_id=pending_dispatch.id,
                    )
                    if terminalized:
                        counts["dispatch_generation_refunded"] += 1
                        cleanup_generation = True
                else:
                    terminalized = await refund_rerender(
                        session,
                        pending_dispatch.job_id,
                        pending_dispatch.operation_id,
                        outbox_dispatch_id=pending_dispatch.id,
                    )
                    if terminalized:
                        counts["dispatch_rerender_refunded"] += 1
                await session.commit()
                if cleanup_generation:
                    cleanup_job_dir(str(pending_dispatch.job_id))
                continue
            dispatch_created_at = pending_dispatch.created_at
            if dispatch_created_at.tzinfo is None:
                dispatch_created_at = dispatch_created_at.replace(tzinfo=timezone.utc)
            if pending_dispatch.attempt_count >= 5 and dispatch_created_at <= cutoff:
                if pending_dispatch.kind == "generation":
                    terminalized = await refund_generation(
                        session,
                        pending_dispatch.job_id,
                        status="failed",
                        error=UNDISPATCHED_OPERATION_ERROR,
                        outbox_dispatch_id=pending_dispatch.id,
                    )
                    if terminalized:
                        counts["dispatch_generation_refunded"] += 1
                else:
                    terminalized = await refund_rerender(
                        session,
                        pending_dispatch.job_id,
                        pending_dispatch.operation_id,
                        outbox_dispatch_id=pending_dispatch.id,
                    )
                    if terminalized:
                        counts["dispatch_rerender_refunded"] += 1
                await session.commit()
                continue
            # A row that arrived after discovery keeps its durable kick and is
            # left untouched; never enter a 180-second wait with this DB
            # session open.
            if pending_dispatch.execution_target is None and shared_target is None:
                continue
            outcome = await publish_dispatch(
                session,
                pending_dispatch.id,
                send=_send_job_dispatch_message,
                allow_republish=pending_dispatch.state == "published",
                routing=routing,
                execution_target=shared_target,
            )
            if outcome == "published":
                if pending_dispatch.kind == "generation":
                    if await mark_generation_dispatched(session, pending_dispatch.job_id):
                        counts["dispatch_generation_published"] += 1
                else:
                    if await mark_rerender_dispatched(
                        session,
                        pending_dispatch.job_id,
                        pending_dispatch.operation_id,
                    ):
                        counts["dispatch_rerender_published"] += 1
                await session.commit()
                continue
            if outcome not in {"pending", "send_failed"}:
                continue

            refreshed = await session.get(
                JobDispatch,
                pending_dispatch.id,
                populate_existing=True,
            )
            created_at = refreshed.created_at if refreshed is not None else None
            if created_at is not None and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            if refreshed is None or refreshed.attempt_count < 5 or created_at is None or created_at > cutoff:
                continue
            if refreshed.kind == "generation":
                if await refund_generation(
                    session,
                    refreshed.job_id,
                    status="failed",
                    error=UNDISPATCHED_OPERATION_ERROR,
                    require_undispatched=True,
                    outbox_dispatch_id=refreshed.id,
                ):
                    counts["dispatch_generation_refunded"] += 1
            elif await refund_rerender(
                session,
                refreshed.job_id,
                refreshed.operation_id,
                require_undispatched=True,
                outbox_dispatch_id=refreshed.id,
            ):
                counts["dispatch_rerender_refunded"] += 1
            await session.commit()

        claimed_result = await session.execute(
            select(JobDispatch).where(
                JobDispatch.state == "claimed",
                JobDispatch.claimed_at.is_not(None),
                JobDispatch.claimed_at <= retry_cutoff,
            )
        )
        for claimed_dispatch in claimed_result.scalars().all():
            live = _redis.hgetall(f"job:{claimed_dispatch.job_id}")
            if _has_live_post_claim_worker_heartbeat(live, claimed_dispatch, now=now):
                continue
            if claimed_dispatch.kind == "generation":
                terminalized = await refund_generation(
                    session,
                    claimed_dispatch.job_id,
                    status="failed",
                    error=UNDISPATCHED_OPERATION_ERROR,
                    outbox_dispatch_id=claimed_dispatch.id,
                    allow_claimed_outbox=True,
                )
                if terminalized:
                    counts["dispatch_generation_refunded"] += 1
            else:
                terminalized = await refund_rerender(
                    session,
                    claimed_dispatch.job_id,
                    claimed_dispatch.operation_id,
                    outbox_dispatch_id=claimed_dispatch.id,
                    allow_claimed_outbox=True,
                )
                if terminalized:
                    counts["dispatch_rerender_refunded"] += 1
            await session.commit()

        published_result = await session.execute(
            select(JobDispatch).where(
                JobDispatch.state.in_({"published", "claimed"}),
                JobDispatch.published_at.is_not(None),
            )
        )
        for published_dispatch in published_result.scalars().all():
            if published_dispatch.kind == "generation":
                if await mark_generation_dispatched(session, published_dispatch.job_id):
                    counts["generation_backfilled"] += 1
            elif await mark_rerender_dispatched(
                session,
                published_dispatch.job_id,
                published_dispatch.operation_id,
            ):
                counts["rerender_backfilled"] += 1
        await session.commit()

        generation_result = await session.execute(
            select(Job).where(
                Job.status.in_({"queued", "processing"}),
                Job.generation_dispatched_at.is_(None),
                Job.generation_refunded_at.is_(None),
                Job.created_at <= cutoff,
            )
        )
        for job in generation_result.scalars().all():
            dispatch_exists = await session.scalar(
                select(JobDispatch.id).where(JobDispatch.job_id == job.id, JobDispatch.kind == "generation").limit(1)
            )
            if dispatch_exists is not None:
                continue
            live = _redis.hgetall(f"job:{job.id}")
            if _redis_has_dispatch_evidence(
                live,
                operation_id=None,
                operation_started_at=job.created_at,
            ):
                if await mark_generation_dispatched(session, job.id):
                    counts["generation_backfilled"] += 1
            elif await refund_generation(
                session,
                job.id,
                status="failed",
                error=UNDISPATCHED_OPERATION_ERROR,
                require_undispatched=True,
            ):
                counts["generation_refunded"] += 1

        rerender_result = await session.execute(
            select(Job).where(
                Job.rerender_state == "debited",
                Job.rerender_dispatched_at.is_(None),
                Job.rerender_debited_at.is_not(None),
                Job.rerender_debited_at <= cutoff,
            )
        )
        for job in rerender_result.scalars().all():
            operation_id = job.rerender_operation_id
            if operation_id is None:
                logger.critical("Rerender debited sem operation ID job=%s; no-op seguro", job.id)
                _send_admin_alert(
                    "ClipIA - reconciliador encontrou rerender sem operation ID",
                    f"Job {job.id}: rerender_state=debited sem operation ID; nenhuma cobranca foi inferida.",
                )
                continue
            dispatch_exists = await session.scalar(
                select(JobDispatch.id)
                .where(
                    JobDispatch.job_id == job.id,
                    JobDispatch.kind == "rerender",
                    JobDispatch.operation_id == operation_id,
                )
                .limit(1)
            )
            if dispatch_exists is not None:
                continue
            live = _redis.hgetall(f"job:{job.id}")
            if _redis_has_dispatch_evidence(
                live,
                operation_id=operation_id,
                operation_started_at=job.rerender_debited_at,
            ):
                if await mark_rerender_dispatched(session, job.id, operation_id):
                    counts["rerender_backfilled"] += 1
            elif await refund_rerender(session, job.id, operation_id, require_undispatched=True):
                counts["rerender_refunded"] += 1

        for raw_key in list(_redis.scan_iter(match="job:*:cancelled", count=200)):
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            raw_job_id = key.removeprefix("job:").removesuffix(":cancelled")
            try:
                parsed_job_id = uuid.UUID(raw_job_id)
            except ValueError:
                _redis.delete(key)
                counts["cancel_flags_removed"] += 1
                continue
            job = await session.get(Job, parsed_job_id)
            active = job is not None and job.status in {"queued", "processing", "cancelling", "finalizing"}
            delivered = job is not None and (
                job.video_url is not None or job.completed_at is not None or job.status in {"editable", "completed"}
            )
            if job is None or delivered or not active:
                _redis.delete(key)
                counts["cancel_flags_removed"] += 1
                continue
            ttl = _redis.ttl(key)
            if ttl == -1:
                _redis.expire(key, _CANCEL_FLAG_TTL_SECONDS)
                counts["cancel_flags_ttl_applied"] += 1

        await session.commit()
        reconcile_again = (await session.scalar(select(JobDispatch.id).where(*due_predicates).limit(1))) is not None
    if reconcile_again:
        reconcile_undispatched_job_operations.apply_async(queue=DISPATCH_QUEUE)
    return counts


async def _drain_refine_balance_outbox_async() -> dict[str, int]:
    """Project every durable SQL refine balance to the ba03321 Redis contract."""
    from sqlalchemy import func, select

    from app.db.engine import worker_session as async_session
    from app.db.models import RefineBalanceOutbox, User
    from app.services.refine_balance import ensure_refine_balance_projection, sync_refine_balance_projection

    projected = 0
    async with async_session() as session:
        result = await session.execute(
            select(RefineBalanceOutbox.id)
            .join(User, User.id == RefineBalanceOutbox.user_id)
            .where(
                RefineBalanceOutbox.applied_at.is_(None),
                User.script_refine_redis_migrated.is_(True),
            )
            .order_by(RefineBalanceOutbox.user_id, RefineBalanceOutbox.version)
        )
        projection_ids = list(result.scalars().all())
        for projection_id in projection_ids:
            if await sync_refine_balance_projection(session, projection_id, _redis):
                projected += 1
        mismatches = 0
        users_result = await session.execute(
            select(User.id, User.script_refine_version, User.script_refine_pending).where(
                User.script_refine_redis_migrated.is_(True)
            )
        )
        for user_id, version, balance_after in users_result.all():
            try:
                if ensure_refine_balance_projection(
                    _redis,
                    user_id=user_id,
                    version=int(version or 0),
                    balance_after=float(balance_after or 0.0),
                ):
                    projected += 1
            except Exception:  # noqa: BLE001 - a mismatch must block rollback, not stop the audit
                mismatches += 1
                logger.exception("Projecao legacy de refino divergente user=%s", user_id)
        pending_rows = int(
            await session.scalar(
                select(func.count())
                .select_from(RefineBalanceOutbox)
                .join(User, User.id == RefineBalanceOutbox.user_id)
                .where(
                    RefineBalanceOutbox.applied_at.is_(None),
                    User.script_refine_redis_migrated.is_(True),
                )
            )
            or 0
        )
        remaining = pending_rows + mismatches
    return {"projected": projected, "remaining": remaining}


async def _reconcile_credit_ledger_async() -> dict:
    """Record the daily shadow comparison without repairing either side."""
    from app.db.engine import worker_session as async_session
    from app.services.credit_ledger import reconcile_credit_ledger

    async with async_session() as session:
        result = await reconcile_credit_ledger(session)
        await session.commit()
    if not result["is_clean"]:
        logger.critical(
            "Credit ledger divergence: users=%d mismatches=%d max_abs_difference=%d",
            result["user_count"],
            result["mismatch_count"],
            result["max_abs_difference"],
        )
        _send_admin_alert(
            "ClipIA - divergencia no ledger de creditos",
            "A reconciliacao append-only detectou "
            f"{result['mismatch_count']} usuario(s) divergentes; "
            f"diferenca absoluta maxima={result['max_abs_difference']}. "
            "O modo enforce permanece bloqueado.",
        )
    return result


async def _prepare_refine_balance_rollback_async() -> dict[str, int]:
    """Verify Redis and atomically hand authority to the ba03321 binary."""
    from sqlalchemy import func, or_, select

    from app.db.engine import worker_session as async_session
    from app.db.models import RefineBalanceOutbox, User
    from app.services.refine_balance import ensure_refine_balance_projection

    drained = await _drain_refine_balance_outbox_async()
    result = {**drained, "handed_off": 0}
    if drained["remaining"]:
        return result

    async with async_session() as session:
        users_result = await session.execute(
            select(User)
            .where(
                or_(
                    User.script_refine_redis_migrated.is_(True),
                    func.abs(User.script_refine_pending) > 0.000001,
                )
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        authority_users = list(users_result.scalars().all())
        inconsistent_users = [
            user
            for user in authority_users
            if not user.script_refine_redis_migrated and abs(float(user.script_refine_pending or 0.0)) > 0.000001
        ]
        if inconsistent_users:
            await session.rollback()
            result["remaining"] = len(inconsistent_users)
            return result
        users = [user for user in authority_users if user.script_refine_redis_migrated]
        pending_rows = int(
            await session.scalar(
                select(func.count())
                .select_from(RefineBalanceOutbox)
                .join(User, User.id == RefineBalanceOutbox.user_id)
                .where(
                    RefineBalanceOutbox.applied_at.is_(None),
                    User.script_refine_redis_migrated.is_(True),
                )
            )
            or 0
        )
        mismatches = 0
        for user in users:
            try:
                if ensure_refine_balance_projection(
                    _redis,
                    user_id=user.id,
                    version=int(user.script_refine_version or 0),
                    balance_after=float(user.script_refine_pending or 0.0),
                ):
                    result["projected"] += 1
            except Exception:  # noqa: BLE001 - any mismatch blocks the authority switch
                mismatches += 1
                logger.exception("Handoff legacy de refino divergente user=%s", user.id)
        if pending_rows or mismatches:
            await session.rollback()
            result["remaining"] = pending_rows + mismatches
            return result

        for user in users:
            user.script_refine_pending = 0.0
            user.script_refine_redis_migrated = False
        await session.commit()
        result["handed_off"] = len(users)
    return result


async def _find_orphan_queued_jobs_async() -> list[str]:
    """Retorna os IDs de jobs em ``queued`` (Postgres) ha mais de 6h (chain provavelmente morta).

    ATENCAO: o Postgres fica "queued" durante TODO o processamento (o status vivo anda so
    no Redis; o Postgres muda no finalize/falha). Alem disso a fila e solo/concurrency=1:
    com lote de temas, um job pode esperar horas em queued LEGITIMAMENTE. Por isso o cutoff
    e 6h — o caso comum de travamento (processing estagnado) e coberto pelo watchdog de
    heartbeat (:func:`_watchdog_pass`), que age em minutos.
    """
    from sqlalchemy import select

    from app.db.engine import worker_session as async_session  # NullPool: seguro com asyncio.run() por task
    from app.db.models import Job

    cutoff = datetime.now(timezone.utc) - timedelta(hours=ORPHAN_QUEUED_CUTOFF_HOURS)
    async with async_session() as session:
        result = await session.execute(select(Job.id).where(Job.status == "queued", Job.created_at <= cutoff))
        return [str(jid) for jid in result.scalars().all()]


def _reap_orphan_queued_jobs() -> int:
    """Compatibility entrypoint delegated to the marker-aware reconciler."""
    result = asyncio.run(_reconcile_undispatched_job_operations_async())
    return result["generation_refunded"] + result["rerender_refunded"]


# ── Watchdog de jobs travados em processamento ─────────────────────────────────
# Time limits do Celery NAO funcionam no pool solo do Windows (comprovado: task de
# compose com hard limit de 540s rodou 3h39). E uma task beat nao serve de vigia:
# ela entraria na MESMA fila solo que o job travado ocupa. Por isso o watchdog roda
# numa thread daemon do proprio processo do worker (o job ocupado esta em
# subprocess/IO, entao o GIL nao bloqueia a thread).

_WATCHDOG_INTERVAL_SECONDS = 300
_WATCHDOG_DEFAULT_LIMIT = 900
# Limiar de silencio (sem _update_job) por etapa, em segundos. Conservador de
# proposito: falso-positivo = job vivo morto + estorno indevido. As etapas longas
# (imagens IA, clipes IA) batem heartbeat por item, entao o silencio legitimo e curto.
_WATCHDOG_STEP_LIMITS = {
    "scripting": 300,
    "generating_images": 600,
    "generating_videos": 1500,
    "tts": 600,
    "transcribing": 300,
    "media": 900,
    "compositing": 1200,
    "finalizing": 300,
    # status "rendering" (re-render/export via Remotion)
    "preparing": 600,
    "encoding": 1800,
}
WATCHDOG_STUCK_ERROR = (
    "Geração interrompida por falta de progresso na etapa '{step}' (sem atualização há {minutes}min). "
    "O crédito foi devolvido."
)


def _watchdog_pass() -> int:
    """Varre os hashes ``job:*`` e mata jobs ativos com heartbeat estagnado.

    Acao dupla: seta a flag de cancelamento (a chain aborta no proximo checkpoint
    ``_check_cancelled``) e marca failed + estorna via ``_refund_job_credit``
    (idempotente — se a chain ainda estiver viva e cair no checkpoint, o cancel
    nao estorna de novo). Retorna quantos jobs foram ceifados.
    """
    reaped = 0
    now = datetime.now(timezone.utc)
    for raw_key in _redis.scan_iter(match="job:*", count=200):
        key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
        if key.count(":") != 1:
            continue  # flags auxiliares (job:{id}:cancelled etc.), nao o hash do job
        data = _redis.hgetall(key)
        status = data.get("status")
        if status not in ("processing", "rendering"):
            continue
        job_id = key.split(":", 1)[1]

        updated_raw = data.get("updated_at")
        if not updated_raw:
            # Job de antes do heartbeat existir: semeia a base agora e decide na
            # proxima passada (autocura, nunca mata sem referencia de tempo).
            _redis.hset(key, mapping={"updated_at": now.isoformat()})
            continue
        try:
            last_update = datetime.fromisoformat(updated_raw)
        except ValueError:
            _redis.hset(key, mapping={"updated_at": now.isoformat()})
            continue

        step = data.get("current_step") or ""
        limit = _WATCHDOG_STEP_LIMITS.get(step, _WATCHDOG_DEFAULT_LIMIT)
        elapsed = (now - last_update).total_seconds()
        if elapsed <= limit:
            continue

        if status == "rendering":
            operation_id = data.get("rerender_operation_id")
            if not operation_id:
                logger.critical("Watchdog: rerender travado sem operation ID job=%s; no-op seguro", job_id)
                _send_admin_alert(
                    "ClipIA - watchdog encontrou rerender sem operation ID",
                    f"Job {job_id}: rendering travado sem rerender_operation_id; nenhuma cobranca foi inferida.",
                )
                continue
            if not _claim_stuck_watchdog_snapshot(
                job_id,
                status=status,
                updated_at=updated_raw,
                operation_id=operation_id,
            ):
                continue
            message = (
                f"Re-render interrompido por falta de progresso na etapa '{step or '?'}' "
                f"(sem atualização há {int(elapsed // 60)}min). O crédito foi devolvido."
            )
            logger.error(
                "Watchdog: rerender %s op=%s travado (%s ha %.0fs > %ds)",
                job_id,
                operation_id,
                step,
                elapsed,
                limit,
            )
            if not _refund_rerender_operation(job_id, operation_id):
                _redis.delete(f"job:{job_id}:cancelled")
                continue
            _update_rerender_terminal(
                job_id,
                operation_id,
                status="error",
                error=message,
                detail=message,
            )
        else:
            if not _claim_stuck_watchdog_snapshot(
                job_id,
                status=status,
                updated_at=updated_raw,
                operation_id=None,
            ):
                continue
            message = WATCHDOG_STUCK_ERROR.format(step=step or "?", minutes=int(elapsed // 60))
            logger.error(
                "Watchdog: job %s travado (%s ha %.0fs > %ds) — cancelando e estornando",
                job_id,
                step,
                elapsed,
                limit,
            )
            if not _refund_job_credit(job_id, "failed", message):
                _redis.delete(f"job:{job_id}:cancelled")
                continue
        _enqueue_dead_letter(job_id, message)
        reaped += 1
    return reaped


def _watchdog_loop() -> None:
    while True:
        try:
            reaped = _watchdog_pass()
            if reaped:
                logger.warning("Watchdog reaped %d stuck job(s)", reaped)
        except Exception:
            logger.exception("Watchdog pass falhou (segue tentando)")
        time.sleep(_WATCHDOG_INTERVAL_SECONDS)


try:  # pragma: no cover - wiring do worker real; testes chamam _watchdog_pass direto
    from celery.signals import worker_ready

    @worker_ready.connect
    def _start_watchdog_thread(**_kwargs):
        thread = threading.Thread(target=_watchdog_loop, daemon=True, name="stuck-job-watchdog")
        thread.start()
        logger.info("Watchdog de jobs travados ativo (passada a cada %ds)", _WATCHDOG_INTERVAL_SECONDS)
except ImportError:  # pragma: no cover
    pass


@celery_app.task(name="cleanup_old_jobs")
def cleanup_old_jobs() -> dict[str, int]:
    reaped = _reap_orphan_queued_jobs()
    result = asyncio.run(_cleanup_old_jobs_async())
    result["reaped_orphan_jobs"] = reaped
    return result


@celery_app.task(name="kick_job_dispatch")
def kick_job_dispatch(dispatch_id: str, kick_token: str) -> dict[str, str | int | None]:
    """Publish one outbox row, with a periodic reconciler as durable fallback."""
    from app.services.dispatch_outbox import release_owned_dispatch_kick

    try:
        parsed_dispatch_id = uuid.UUID(dispatch_id)
    except (TypeError, ValueError):
        release_owned_dispatch_kick(_redis, dispatch_id, kick_token)
        return {"dispatch_id": str(dispatch_id), "outcome": "invalid"}

    try:
        result = asyncio.run(_publish_pending_job_dispatches_async(parsed_dispatch_id))
        next_dispatch_id = result.get("next_dispatch_id")
        if isinstance(next_dispatch_id, str):
            kick_job_dispatch.apply_async(
                args=(next_dispatch_id, str(uuid.uuid4())),
                queue=DISPATCH_QUEUE,
            )
        return result
    finally:
        release_owned_dispatch_kick(_redis, parsed_dispatch_id, kick_token)


@celery_app.task(name="reconcile_undispatched_job_operations")
def reconcile_undispatched_job_operations() -> dict[str, int]:
    return asyncio.run(_reconcile_undispatched_job_operations_async())


@celery_app.task(name="reconcile_payment_checkout_dispatches")
def reconcile_payment_checkout_dispatches() -> dict[str, int]:
    return asyncio.run(_reconcile_payment_checkout_dispatches_async())


@celery_app.task(name="dispatch_meta_conversions")
def dispatch_meta_conversions() -> dict[str, int]:
    return asyncio.run(_dispatch_meta_conversions_async())


@celery_app.task(name="drain_refine_balance_outbox")
def drain_refine_balance_outbox() -> dict[str, int]:
    return asyncio.run(_drain_refine_balance_outbox_async())


@celery_app.task(name="reconcile_credit_ledger")
def reconcile_credit_ledger_task() -> dict:
    return asyncio.run(_reconcile_credit_ledger_async())


@celery_app.task(name="cleanup_orphan_files")
def cleanup_orphan_files() -> dict[str, int]:
    return asyncio.run(_cleanup_orphan_files_async())


@celery_app.task(name="generate_script", bind=True, soft_time_limit=120, time_limit=150)
def task_generate_script(
    self,
    job_id: str,
    topic: str,
    style: str,
    duration_target: int,
    template_id: str = "stock_narration",
    trend_context: str | None = None,
    dispatch_id: str | None = None,
    broker_task_id: str | None = None,
) -> dict:
    effective_task_id = broker_task_id or getattr(getattr(self, "request", None), "id", None)
    if dispatch_id is None:
        if not _mark_generation_worker_started(job_id):
            return {"cancelled": True}
    elif not _mark_generation_worker_started(job_id, dispatch_id, effective_task_id):
        raise Ignore()
    try:
        if _check_cancelled(job_id):
            return {"cancelled": True}
        job_dir = get_job_dir(job_id)
        script_path = job_dir / "script.json"
        if script_path.exists():
            # Roteiro pronto: custom_script do usuario (preview editado) OU retry de uma
            # task que ja gerou — reusa sem nova chamada de LLM.
            _update_job(job_id, "processing", "scripting", 0.1, detail="Usando roteiro pronto...")
            script = _read_json_file(script_path)
        else:
            _update_job(job_id, "processing", "scripting", 0.1, detail="Gerando roteiro com IA...")
            force_dialogue = _redis_hget(f"job:{job_id}", "narration_mode") == "dialogue"
            script = generate_script(
                topic,
                style,
                duration_target,
                template_id=template_id,
                trend_context=trend_context,
                force_dialogue=force_dialogue,
            )
            script_path.write_text(json.dumps(script, ensure_ascii=False, indent=2), encoding="utf-8")

        # Validate script
        scenes = script.get("scenes", [])
        if not scenes:
            raise ValueError("Script has no scenes")
        total_dur = sum(s.get("duration_hint", 7) for s in scenes)
        logger.info(
            f"Script: {len(scenes)} scenes, {total_dur}s total, {len(script.get('narration', '').split())} words"
        )

        # Q7: cascata caiu no provedor free = roteiro de qualidade reduzida. Flag no hash
        # (grid le em tempo real) + o llm_provider dentro do script persiste no Postgres.
        from app.services.llm import DEGRADED_PROVIDER_LABEL

        if script.get("llm_provider") == DEGRADED_PROVIDER_LABEL:
            # mapping= (nao posicional): assinatura unica que o FakeRedis dos testes suporta.
            _redis.hset(f"job:{job_id}", mapping={"degraded": "1"})
            logger.warning(f"Job {job_id}: roteiro atendido pelo provedor FREE (qualidade reduzida).")

        _update_job(job_id, "processing", "scripting", 0.16, detail="Roteiro gerado com sucesso.")
        script["_duration_target"] = duration_target
        return script
    except SoftTimeLimitExceeded as e:
        _retry_or_fail(self, job_id, e, "Script generation timed out (LLM demorou demais).", [10, 30])
    except Exception as e:
        _retry_or_fail(self, job_id, e, f"Script generation failed: {e}", [10, 30])


@celery_app.task(name="synthesize_audio", bind=True, soft_time_limit=120, time_limit=150)
def task_synthesize_audio(self, script: dict, job_id: str, template_id: str = "stock_narration") -> str:
    try:
        if isinstance(script, dict) and script.get("cancelled"):
            return ""
        if _check_cancelled(job_id):
            return ""

        _update_job(job_id, "processing", "tts", 0.25, detail="Sintetizando narracao...")
        job_dir = get_job_dir(job_id)
        output_path = str(job_dir / "narration.wav")
        duration_target = script.get("_duration_target", 0)

        # Check if job has custom voice config (v2) or use template default
        voice_provider_name = _redis_hget(f"job:{job_id}", "voice_provider") or "edge"
        voice_config_raw = _redis_hget(f"job:{job_id}", "voice_config")
        voice_config = json.loads(voice_config_raw) if voice_config_raw else None
        narration_mode = _redis_hget(f"job:{job_id}", "narration_mode") or "single"
        template = get_template(template_id)

        if template.script.is_dialogue or narration_mode == "dialogue":
            from app.services.dialogue import synthesize_dialogue

            synthesize_dialogue(script["scenes"], output_path, duration_target=duration_target)
        elif voice_provider_name == "custom":
            raise RuntimeError("Custom generation paths are disabled; upload audio to an owned job")
        elif voice_provider_name == "elevenlabs":
            # ElevenLabs premium TTS
            from app.services.elevenlabs_provider import ElevenLabsProvider

            provider = ElevenLabsProvider()
            voice_id = voice_config.get("voice_id", "") if voice_config else ""
            if not voice_id and template.voice.provider == "elevenlabs":
                voice_id = template.voice.voice_id
            if not voice_id:
                raise RuntimeError("No ElevenLabs voice_id specified")
            asyncio.run(
                provider.synthesize(
                    text=script["narration"],
                    output_path=output_path,
                    voice_id=voice_id,
                    duration_target=duration_target,
                )
            )
        else:
            # Edge TTS (default, free)
            voice_id = (voice_config or {}).get(
                "voice_id",
                template.voice.voice_id if template.voice.provider == "edge" else "pt-BR-AntonioNeural",
            )
            rate = (voice_config or {}).get("rate", template.voice.rate if template.voice.provider == "edge" else -10)
            pitch = (voice_config or {}).get("pitch", template.voice.pitch if template.voice.provider == "edge" else 5)
            synthesize_narration(
                text=script["narration"],
                output_path=output_path,
                duration_target=duration_target,
                voice_id=voice_id,
                rate=rate,
                pitch=pitch,
            )

        # Validate audio exists and has reasonable duration
        if not Path(output_path).exists():
            raise RuntimeError("TTS produced no output file")
        size = Path(output_path).stat().st_size
        if size < 10000:  # < 10KB = probably empty/corrupt
            raise RuntimeError(f"TTS output too small ({size} bytes)")

        _update_job(job_id, "processing", "tts", 0.35, detail="Validando audio...")
        _update_job(job_id, "processing", "tts", 0.4, detail="Narracao pronta.")
        logger.info(f"TTS output: {size / 1024:.0f}KB (provider={voice_provider_name})")
        return output_path
    except SoftTimeLimitExceeded as e:
        _retry_or_fail(self, job_id, e, "TTS timed out (sintetizacao demorou demais).", [5, 15])
    except Exception as e:
        _retry_or_fail(self, job_id, e, f"TTS failed: {e}", [5, 15])


@celery_app.task(name="transcribe_audio", bind=True, soft_time_limit=120, time_limit=150)
def task_transcribe_audio(self, audio_path: str, job_id: str) -> dict:
    try:
        if not audio_path or _check_cancelled(job_id):
            return {"cancelled": True}
        _update_job(job_id, "processing", "transcribing", 0.45, detail="Transcrevendo com Whisper...")
        words = transcribe_with_timestamps(audio_path)
        job_dir = get_job_dir(job_id)
        (job_dir / "words.json").write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
        script = _read_json_file(job_dir / "script.json")

        if not words:
            raise RuntimeError("Whisper produced no word timestamps")

        logger.info(f"Transcription: {len(words)} words, last word at {words[-1]['end']:.1f}s")
        _update_job(job_id, "processing", "transcribing", 0.5, detail="Transcricao concluida.")
        return {"words": words, "script": script, "audio_path": audio_path}
    except SoftTimeLimitExceeded:
        _handle_soft_timeout(job_id, "transcribe_audio")
        raise
    except Exception as e:
        _fail_job(job_id, f"Transcription failed: {e}")
        raise


@celery_app.task(name="fetch_media", bind=True, soft_time_limit=300, time_limit=360)
def task_fetch_media(self, data: dict, job_id: str, template_id: str = "stock_narration") -> dict:
    try:
        if data.get("cancelled") or _check_cancelled(job_id):
            return {"cancelled": True}
        from app.services.media_library import pick_clip
        from app.templates import get_template

        template = get_template(template_id)
        if template.media.source == "ai_image":
            image_paths = data.get("image_paths")
            if not image_paths:
                img_dir = get_job_dir(job_id) / "images"
                image_paths = sorted(str(p) for p in img_dir.glob("scene_*.png"))
            data["media_paths"] = image_paths
            _update_job(job_id, "processing", "media", 0.65, detail="Imagens IA ja geradas, skip Pexels.")
            return data
        if template.media.source == "ai_video":
            video_paths = data.get("video_paths")
            if not video_paths:
                vid_dir = get_job_dir(job_id) / "videos"
                video_paths = sorted(str(p) for p in vid_dir.glob("scene_*.mp4"))
            data["media_paths"] = video_paths
            _update_job(job_id, "processing", "media", 0.65, detail="Clipes IA ja gerados, skip Pexels.")
            return data
        _update_job(job_id, "processing", "media", 0.55, detail="Buscando videos...")
        script = data["script"]
        job_dir = get_job_dir(job_id)
        media_dir = job_dir / "media"
        media_dir.mkdir(exist_ok=True)

        media_paths = []

        if template.media.source == "local":
            # Biblioteca local (Drive): 1 clip/cena por busca semantica (CLIP) + pool
            # anti-repeticao. Fallback aleatorio se nao houver embeddings/dep. loop_single
            # => 1 clip (busca pelo tema) pro video todo.
            from app.services.drive_library import search_clips

            tag = template.media.library_tag or "satisfying"
            topic = data.get("topic", "")
            if template.media.loop_single:
                clips = search_clips(topic, tag, k=1)
                clip = clips[0] if clips else pick_clip(tag)
                if clip is None:
                    raise RuntimeError(f"No clips in library '{tag}'")
                dest = str(media_dir / "background.mp4")
                shutil.copy2(str(clip), dest)
                media_paths = [dest]
                logger.info(f"Local clip (semantic): {clip.name} (will loop)")
            else:
                used_names: set[str] = set()
                for i, scene in enumerate(script["scenes"]):
                    if _check_cancelled(job_id):
                        return {"cancelled": True}
                    kw = scene.get("keywords_en") or []
                    query = scene.get("visual_hint") or (kw[0] if kw else None) or scene.get("text") or topic
                    _update_job(
                        job_id,
                        "processing",
                        "media",
                        0.55,
                        detail=f"Buscando fundo (cena {i + 1}/{len(script['scenes'])})...",
                    )
                    clips = search_clips(query, tag, k=1, exclude=used_names)
                    clip = clips[0] if clips else pick_clip(tag)
                    if clip is None:
                        logger.warning(f"Cena {i}: sem clip para tag '{tag}'")
                        continue
                    used_names.add(clip.name)
                    dest = str(media_dir / f"scene_{i}.mp4")
                    shutil.copy2(str(clip), dest)
                    media_paths.append(dest)
                    logger.info(f"Cena {i}: fundo '{clip.name}' (query='{str(query)[:40]}')")
        else:
            # Pexels per-scene: ranqueia candidatos e baixa o melhor ainda nao usado
            used_clips: set[str] = set()
            for i, scene in enumerate(script["scenes"]):
                if _check_cancelled(job_id):
                    return {"cancelled": True}
                keywords = scene.get("keywords_en", ["nature"])
                _update_job(
                    job_id,
                    "processing",
                    "media",
                    0.55,
                    detail=f"Buscando videos (cena {i + 1}/{len(script['scenes'])})...",
                )
                results = asyncio.run(search_media_for_scene(keywords))
                ordered = order_candidates(results, scene, used_clips)
                if not ordered:
                    logger.warning(f"Scene {i}: no media found for {keywords}")
                    continue
                dest = str(media_dir / f"scene_{i}.mp4")
                for cand in ordered:
                    try:
                        asyncio.run(download_media(cand["url"], dest))
                        media_paths.append(dest)
                        used_clips.add(cand["url"])
                        logger.info(f"Scene {i}: downloaded '{keywords[0]}' (dur={cand.get('duration')}s)")
                        break
                    except Exception as e:
                        logger.warning(f"Scene {i}: download failed, trying next candidate: {e}")
                else:
                    logger.error(f"Scene {i}: all downloads failed")

        if not media_paths:
            raise RuntimeError("No media available")

        logger.info(f"Media: {len(media_paths)} file(s) ready")
        _update_job(job_id, "processing", "media", 0.65, detail="Midias prontas.")
        data["media_paths"] = media_paths
        return data
    except SoftTimeLimitExceeded as e:
        _retry_or_fail(self, job_id, e, "Media fetch timed out (downloads demoraram demais).", [10, 30, 60])
    except Exception as e:
        _retry_or_fail(self, job_id, e, f"Media fetch failed: {e}", [10, 30, 60])


@celery_app.task(name="compose_video", bind=True, soft_time_limit=480, time_limit=540, max_retries=None)
def task_compose_video(self, data: dict, job_id: str, template_id: str = "stock_narration") -> str:
    enforce_notebook_render_admission(self)
    try:
        if data.get("cancelled") or _check_cancelled(job_id):
            return ""
        from app.templates import get_template

        template = get_template(template_id)

        _update_job(job_id, "processing", "compositing", 0.7, detail="Montando video com FFmpeg...")
        job_dir = get_job_dir(job_id)
        output_path = str(job_dir / "final.mp4")

        from app.job_config import resolve_job_flag

        audio_path = data["audio_path"]
        if resolve_job_flag(_redis, job_id, "sfx_enabled", settings.SFX_ENABLED):
            from app.services.sfx import mix_transitions

            scene_durs = [s.get("duration_hint", 0) for s in data["script"]["scenes"]]
            audio_path = mix_transitions(audio_path, scene_durs, str(job_dir / "narration_sfx.wav"))

        from app.services.music import resolve_music_path

        music_enabled = resolve_job_flag(_redis, job_id, "music_enabled", settings.AUTO_MUSIC_ENABLED)
        music_path = resolve_music_path(template_id) if music_enabled else None
        compose_short(
            scenes=data["script"]["scenes"],
            media_paths=data["media_paths"],
            audio_path=audio_path,
            words=data["words"],
            output_path=output_path,
            layout=template.layout,
            music_path=music_path,
            music_volume=settings.AUTO_MUSIC_VOLUME,
            overlays=data["script"].get("overlays"),
        )
        _update_job(job_id, "processing", "compositing", 0.9, detail="Video montado.")
        if settings.QUALITY_GATE_ENABLED:
            from app.services.quality import inspect_render

            target = data.get("script", {}).get("_duration_target", 0)
            report = inspect_render(output_path, target)
            if not report.ok:
                warning = "; ".join(report.warnings)
                _redis.hset(f"job:{job_id}", "quality_warning", warning)
                logger.warning("Job %s quality gate: %s", job_id, warning)
        return output_path
    except SoftTimeLimitExceeded:
        _handle_soft_timeout(job_id, "compose_video")
        raise
    except Exception as e:
        _fail_job(job_id, f"Compositing failed: {e}")
        raise


def _estimate_api_cost_usd(job_id: str, script_data: dict | None) -> float:
    """Custo ESTIMADO de API do job em USD (constantes ajustaveis em settings).

    Nao instrumenta cada provider (zero risco na pipeline): deriva do que o job
    consumiu — template (fonte de midia), provedor de voz, tamanho da narracao,
    numero de cenas. Estimativa honesta p/ a aba Economia; refine com a fatura.
    """
    key = f"job:{job_id}"
    template = get_template(_redis_hget(key, "template_id") or "stock_narration")
    voice_provider = _redis_hget(key, "voice_provider") or "edge"
    narration_mode = _redis_hget(key, "narration_mode") or "single"
    custom_script = _redis_hget(key, "custom_script") == "1"

    script = script_data or {}
    narration = script.get("narration") or ""
    scenes = script.get("scenes") or []

    cost = 0.0
    if not custom_script:
        cost += settings.API_COST_LLM_PER_CALL_USD  # roteiro
    if voice_provider == "elevenlabs" or narration_mode == "dialogue" or template.voice.provider == "elevenlabs":
        cost += (len(narration) / 1000) * settings.API_COST_ELEVENLABS_PER_1K_CHARS_USD
    cost += settings.API_COST_GROQ_ASR_PER_JOB_USD
    if template.media.source == "ai_image":
        cost += len(scenes) * settings.API_COST_GPT_IMAGE_PER_IMAGE_USD
    elif template.media.source == "ai_video":
        # Seedance cobra por clipe FIXO de VIDEO_GEN_CLIP_SECONDS por cena — nao pelo
        # duration_hint (que so guia a narracao); somar hints distorcia a estimativa.
        cost += len(scenes) * settings.VIDEO_GEN_CLIP_SECONDS * settings.API_COST_SEEDANCE_PER_SECOND_USD
    return round(cost, 4)


def _build_telemetry(job_id: str, script_data: dict | None) -> dict:
    """Duracao por etapa (dos timestamps t:{step} do hash) + custo estimado de API."""
    key = f"job:{job_id}"
    data = _redis.hgetall(key)
    starts: list[tuple[str, datetime]] = []
    for field, raw in data.items():
        if not str(field).startswith("t:"):
            continue
        try:
            starts.append((str(field)[2:], datetime.fromisoformat(str(raw))))
        except ValueError:
            continue
    starts.sort(key=lambda item: item[1])

    now = datetime.now(timezone.utc)
    steps: dict[str, float] = {}
    for i, (step, started) in enumerate(starts):
        ended = starts[i + 1][1] if i + 1 < len(starts) else now
        steps[step] = round((ended - started).total_seconds(), 1)

    created_raw = data.get("created_at")
    try:
        total = round((now - datetime.fromisoformat(str(created_raw))).total_seconds(), 1) if created_raw else None
    except ValueError:
        total = None

    return {
        "steps": steps,
        "total_seconds": total,
        "api_cost_usd_est": _estimate_api_cost_usd(job_id, script_data),
    }


def _video_ready_recipient(job_id: str) -> tuple[str | None, str | None, str | None] | None:
    """Email, nome e tema do dono do job (None se o job/dono nao existir)."""
    from sqlalchemy import select

    from app.db.engine import worker_session as async_session  # NullPool: seguro com asyncio.run() por task
    from app.db.models import Job, User

    async def _fetch():
        async with async_session() as session:
            row = await session.execute(
                select(User.email, User.name, Job.topic).join(User, User.id == Job.user_id).where(Job.id == job_id)
            )
            return row.first()

    row = asyncio.run(_fetch())
    return (row[0], row[1], row[2]) if row else None


def _send_video_ready_email(job_id: str) -> None:
    """Chama o usuario de volta quando o video vira editavel (jobs levam 3-10 min).

    1x por job (SET NX — retry do finalize/re-render nao repete) e best-effort:
    notificacao NUNCA falha o finalize.
    """
    try:
        if not _redis.set(f"job:{job_id}:notified", "1", nx=True, ex=7 * 86400):
            return  # ja notificado
        info = _video_ready_recipient(job_id)
        if not info or not info[0]:
            return
        email, name, topic = info
        send_video_ready_email(email, name or "criador(a)", topic or "seu video", job_id)
    except Exception:  # noqa: BLE001 — notificacao nunca derruba o finalize
        logger.exception("Falha ao enviar email de video pronto (job %s)", job_id)


def _claim_generation_finalize(job_id: str) -> str:
    from app.db.engine import worker_session as async_session
    from app.services.job_operations import claim_generation_finalize

    async def _claim() -> str:
        async with async_session() as session:
            transition = await claim_generation_finalize(session, job_id)
            if transition == "claimed":
                await session.commit()
            return transition

    return asyncio.run(_claim())


def _publish_generation_finalize(
    job_id: str,
    prepared_video: Path,
    prepared_thumbnail: Path,
    *,
    script: dict | None,
    telemetry: dict | None,
) -> str | None:
    """Publish prepared artifacts while holding only the final DB row lock."""
    from app.db.engine import worker_session as async_session
    from app.services.job_operations import finalize_generation

    output_dir = get_output_dir()
    canonical_video = output_dir / f"{job_id}.mp4"
    canonical_thumbnail = output_dir / f"{job_id}.jpg"
    token = prepared_video.stem.removeprefix(f".{job_id}.").removesuffix(".prepared")
    backup_video = output_dir / f".{job_id}.{token}.backup.mp4"
    backup_thumbnail = output_dir / f".{job_id}.{token}.backup.jpg"

    async def _publish() -> str | None:
        async with async_session() as session:
            transition = await finalize_generation(
                session,
                job_id,
                script=script,
                video_url=str(canonical_video),
                telemetry=telemetry,
            )
            if transition != "finalized":
                return None

            video_published = False
            thumbnail_published = False
            try:
                if canonical_video.exists():
                    canonical_video.replace(backup_video)
                prepared_video.replace(canonical_video)
                video_published = True
                if prepared_thumbnail.exists():
                    if canonical_thumbnail.exists():
                        canonical_thumbnail.replace(backup_thumbnail)
                    prepared_thumbnail.replace(canonical_thumbnail)
                    thumbnail_published = True
                await session.commit()
            except Exception:
                await session.rollback()
                if video_published:
                    canonical_video.unlink(missing_ok=True)
                if backup_video.exists():
                    backup_video.replace(canonical_video)
                if thumbnail_published:
                    canonical_thumbnail.unlink(missing_ok=True)
                if backup_thumbnail.exists():
                    backup_thumbnail.replace(canonical_thumbnail)
                raise
            backup_video.unlink(missing_ok=True)
            backup_thumbnail.unlink(missing_ok=True)
            return str(canonical_video)

    try:
        return asyncio.run(_publish())
    finally:
        backup_video.unlink(missing_ok=True)
        backup_thumbnail.unlink(missing_ok=True)


@celery_app.task(name="finalize", bind=True, soft_time_limit=120, time_limit=150)
def task_finalize(self, video_path: str, job_id: str) -> str:
    prepared_video: Path | None = None
    prepared_thumbnail: Path | None = None
    final_src: str | None = None
    try:
        if not video_path or _check_cancelled(job_id):
            return ""

        transition = _claim_generation_finalize(job_id)
        output_dir = get_output_dir()
        canonical_video = output_dir / f"{job_id}.mp4"
        canonical_thumbnail = output_dir / f"{job_id}.jpg"
        if transition in {"delivered", "in_progress"}:
            return ""
        if transition == "cancelled":
            canonical_video.unlink(missing_ok=True)
            canonical_thumbnail.unlink(missing_ok=True)
            _cancel_job(job_id)
            return ""
        if transition != "claimed":
            canonical_video.unlink(missing_ok=True)
            canonical_thumbnail.unlink(missing_ok=True)
            return ""

        # Never expose a stale artifact while this persistent claim prepares
        # the only publication that may become downloadable.
        canonical_video.unlink(missing_ok=True)
        canonical_thumbnail.unlink(missing_ok=True)
        _update_job(job_id, "processing", "finalizing", 0.95, detail="Salvando video final...")

        job_dir = get_job_dir(job_id)
        script_path = job_dir / "script.json"
        script_data = _read_json_file(script_path) if script_path.exists() else None
        try:
            telemetry = _build_telemetry(job_id, script_data)
        except Exception as tel_err:  # noqa: BLE001 - telemetry is best-effort
            logger.warning("telemetria do job %s falhou: %s", job_id, tel_err)
            telemetry = None

        token = uuid.uuid4().hex
        prepared_video = output_dir / f".{job_id}.{token}.prepared.mp4"
        prepared_thumbnail = output_dir / f".{job_id}.{token}.prepared.jpg"
        final_src = append_outro(video_path)
        shutil.copy2(final_src, prepared_video)
        _write_thumbnail(str(prepared_video), str(prepared_thumbnail))

        final_path = _publish_generation_finalize(
            job_id,
            prepared_video,
            prepared_thumbnail,
            script=script_data,
            telemetry=telemetry,
        )
        if final_path is None:
            return ""

        _redis.delete(f"job:{job_id}:cancelled")
        _send_video_ready_email(job_id)
        _update_generation_completed(job_id, detail="Video final pronto para download.")
        return final_path
    except SoftTimeLimitExceeded:
        _handle_soft_timeout(job_id, "finalize")
        raise
    except Exception as e:
        _fail_job(job_id, f"Finalize failed: {e}")
        raise
    finally:
        if final_src is not None and final_src != video_path:
            Path(final_src).unlink(missing_ok=True)
        if prepared_video is not None:
            prepared_video.unlink(missing_ok=True)
        if prepared_thumbnail is not None:
            prepared_thumbnail.unlink(missing_ok=True)


@celery_app.task(name="rerender_video", bind=True, soft_time_limit=300, time_limit=360, max_retries=None)
def task_rerender_video(
    self,
    job_id: str,
    operation_id: str | None = None,
    dispatch_id: str | None = None,
    broker_task_id: str | None = None,
) -> str:
    """Re-render the edited video for export.

    Hybrid engine: Remotion (fiel ao preview) by default, FFmpeg+NVENC as fallback
    via settings.RENDER_ENGINE. Runs in background — user never waits.
    """
    enforce_notebook_render_admission(self)
    operation_output_path: str | None = None
    effective_task_id = broker_task_id or getattr(getattr(self, "request", None), "id", None)
    if dispatch_id is None:
        if not _claim_rerender_operation(job_id, operation_id, task_id=effective_task_id):
            return ""
    elif not _claim_rerender_operation(job_id, operation_id, dispatch_id, effective_task_id):
        raise Ignore()
    try:
        rerender_t0 = time.monotonic()
        _update_job(job_id, "rendering", "preparing", 0.05, detail="Preparando arquivos para re-render...")
        job_dir = get_job_dir(job_id)
        from app.config import settings
        from app.services.compositor import compose_short

        script_path = job_dir / "script.json"
        if not script_path.exists():
            raise RuntimeError("script.json not found")
        script = _read_json_file(script_path)

        words_path = job_dir / "words.json"
        words = _read_json_file(words_path) if words_path.exists() else []

        audio_path = str(job_dir / "narration.wav")
        if not Path(audio_path).exists():
            raise RuntimeError("narration.wav not found")

        from app.job_config import resolve_job_flag
        from app.services.music import auto_music_asset_id

        template_id = _redis_hget(f"job:{job_id}", "template_id") or "stock_narration"

        audio_basename = "narration.wav"
        if resolve_job_flag(_redis, job_id, "sfx_enabled", settings.SFX_ENABLED):
            from app.services.sfx import mix_transitions

            scene_durs = [s.get("duration_hint", 0) for s in script.get("scenes", [])]
            audio_path = mix_transitions(audio_path, scene_durs, str(job_dir / "narration_sfx.wav"))
            audio_basename = Path(audio_path).name  # narration_sfx.wav se mixou; senao narration.wav

        music_enabled = resolve_job_flag(_redis, job_id, "music_enabled", settings.AUTO_MUSIC_ENABLED)
        default_music_asset_id = auto_music_asset_id(template_id) if music_enabled else None

        # Collect media file paths
        media_paths = []
        media_dir = job_dir / "media"
        if media_dir.exists():
            # Check for local template background first
            bg_file = media_dir / "background.mp4"
            if bg_file.exists():
                media_paths = [str(bg_file)]
            else:
                for i in range(len(script.get("scenes", []))):
                    scene_file = media_dir / f"scene_{i}.mp4"
                    if scene_file.exists():
                        media_paths.append(str(scene_file))

        if not media_paths:
            # Jobs ai_image (novelinha etc.): cenas sao PNGs em images/ — mesmo fallback
            # do build_composition_props. Sem isso o export do editor falhava com
            # "No media files found" justamente nos templates premium.
            images_dir = job_dir / "images"
            if images_dir.exists():
                media_paths = [str(p) for p in sorted(images_dir.glob("scene_*.png"))]

        if not media_paths:
            raise RuntimeError("No media files found for re-render")
        if settings.RENDER_ENGINE != "remotion" and all(p.endswith(".png") for p in media_paths):
            # compose_short espera videos; job so de imagens exige o engine Remotion.
            raise RuntimeError("Job de imagens IA: export requer RENDER_ENGINE=remotion")

        # Read editor_state
        editor_state_path = job_dir / "editor_state.json"
        comp_data = {}
        if editor_state_path.exists():
            editor_state = json.loads(editor_state_path.read_text(encoding="utf-8"))
            comp_data = editor_state.get("composition", {})

        from app.services.scene_order import apply_scene_order, validate_scene_order

        scene_order = validate_scene_order(comp_data.get("sceneOrder"), len(script.get("scenes", [])), strict=False)
        media_paths = apply_scene_order(media_paths, scene_order)

        if settings.RENDER_ENGINE == "remotion":
            from app.services.remotion import invoke_remotion_render

            operation_suffix = operation_id or "legacy"
            output_path = str(job_dir / f"final_remotion_{operation_suffix}.mp4")
            operation_output_path = output_path
            _update_job(job_id, "rendering", "encoding", 0.2, detail="Renderizando com Remotion...")
            logger.info(f"Starting Remotion re-render for job {job_id}")
            invoke_remotion_render(
                job_id,
                output_path,
                audio_filename=audio_basename,
                default_music_asset_id=default_music_asset_id,
                on_progress=lambda p: _update_job(
                    job_id,
                    "rendering",
                    "encoding",
                    0.2 + (p / 100) * 0.7,
                    detail=f"Renderizando com Remotion... {p}%",
                ),
            )
        else:
            # FFmpeg+NVENC fallback path
            music_path = None
            from app.services.music import legacy_music_url_to_asset_id, resolve_music_asset_path

            music_asset_id = comp_data.get("musicAssetId", default_music_asset_id)
            if "musicAssetId" not in comp_data and "musicUrl" in comp_data:
                music_asset_id = legacy_music_url_to_asset_id(comp_data["musicUrl"])
            if music_asset_id:
                music_file = resolve_music_asset_path(music_asset_id)
                if music_file:
                    music_path = str(music_file)

            operation_suffix = operation_id or "legacy"
            output_path = str(job_dir / f"final_edited_{operation_suffix}.mp4")
            operation_output_path = output_path
            _update_job(job_id, "rendering", "encoding", 0.2, detail="Re-renderizando video...")
            logger.info(f"Starting FFmpeg+NVENC re-render for job {job_id}")

            from app.templates import get_template

            re_template = get_template(template_id)

            compose_short(
                scenes=script.get("scenes", []),
                media_paths=media_paths,
                audio_path=audio_path,
                words=words,
                output_path=output_path,
                music_path=music_path,
                music_volume=comp_data.get("musicVolume", settings.AUTO_MUSIC_VOLUME),
                subtitle_style=comp_data.get("subtitleStyle"),
                layout=re_template.layout,
                overlays=comp_data.get("overlays"),
            )

        _update_job(job_id, "rendering", "finalizing", 0.9, detail="Finalizando re-render...")
        duration = round(time.monotonic() - rerender_t0, 1)
        final_path = _publish_rerender_operation(
            job_id,
            operation_id,
            output_path,
            engine=settings.RENDER_ENGINE,
            duration=duration,
        )
        if final_path is None:
            return ""

        _update_rerender_terminal(
            job_id,
            operation_id,
            status="completed",
            detail="Re-render concluido.",
        )
        logger.info(f"Re-render completed for job {job_id}")
        return final_path
    except SoftTimeLimitExceeded:
        # NAO usar _handle_soft_timeout: ele devolve credit_cost (custo da GERACAO) e
        # marca "failed", bloqueando um editor que continua utilizavel. O export devolve
        # o proprio custo e deixa o job em "error" (re-tentavel).
        if not _refund_rerender_operation(job_id, operation_id):
            raise
        _update_rerender_terminal(
            job_id,
            operation_id,
            status="error",
            error="Re-render demorou demais.",
            detail="O export demorou demais e foi interrompido. Seu credito foi devolvido — tente novamente.",
        )
        _enqueue_dead_letter(job_id, "rerender_video soft timeout")
        raise
    except Exception as e:
        if not _refund_rerender_operation(job_id, operation_id):
            raise
        _update_rerender_terminal(
            job_id,
            operation_id,
            status="error",
            error=str(e),
            detail="Falha no re-render. Seu credito do export foi devolvido — tente novamente.",
        )
        logger.error(f"Re-render failed for job {job_id}: {e}")
        raise
    finally:
        if operation_output_path is not None:
            Path(operation_output_path).unlink(missing_ok=True)
