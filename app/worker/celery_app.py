from datetime import timedelta

from celery import Celery
from celery.schedules import crontab

from app.config import settings, validate_production_settings
from app.worker import worker_heartbeat  # noqa: F401 - registers worker lifecycle handlers

# Falha rápido no boot se JWT_SECRET for fraco/default (evita HMAC silenciosamente errado)
validate_production_settings(settings)

celery_app = Celery("clipia", broker=settings.REDIS_URL, backend=settings.REDIS_URL)

_CONTROL_TASKS = (
    "cleanup_old_jobs",
    "cleanup_orphan_files",
    "reconcile_undispatched_job_operations",
    "drain_refine_balance_outbox",
    "reconcile_payment_checkout_dispatches",
    "reconcile_credit_ledger",
)

celery_app.conf.update(
    task_default_queue=settings.CONTROL_QUEUE,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_time_limit=300,
    task_soft_time_limit=240,
    worker_concurrency=1,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_max_tasks_per_child=50,
    task_routes={task_name: {"queue": settings.CONTROL_QUEUE} for task_name in _CONTROL_TASKS},
    beat_schedule={
        "cleanup-old-jobs": {
            "task": "cleanup_old_jobs",
            "schedule": crontab(hour=4, minute=0),
            "options": {"queue": settings.CONTROL_QUEUE},
        },
        "cleanup-orphan-files": {
            "task": "cleanup_orphan_files",
            "schedule": crontab(hour=4, minute=30, day_of_week=0),
            "options": {"queue": settings.CONTROL_QUEUE},
        },
        "reconcile-undispatched-job-operations": {
            "task": "reconcile_undispatched_job_operations",
            "schedule": timedelta(minutes=10),
            "options": {"queue": settings.CONTROL_QUEUE},
        },
        "drain-refine-balance-outbox": {
            "task": "drain_refine_balance_outbox",
            "schedule": timedelta(minutes=10),
            "options": {"queue": settings.CONTROL_QUEUE},
        },
        "reconcile-payment-checkout-dispatches": {
            "task": "reconcile_payment_checkout_dispatches",
            "schedule": timedelta(minutes=5),
            "options": {"queue": settings.CONTROL_QUEUE},
        },
        "dispatch-meta-conversions": {
            "task": "dispatch_meta_conversions",
            "schedule": timedelta(minutes=5),
        },
        "reconcile-credit-ledger": {
            "task": "reconcile_credit_ledger",
            "schedule": crontab(hour=5, minute=0),
            "options": {"queue": settings.CONTROL_QUEUE},
        },
    },
)

celery_app.autodiscover_tasks(["app.worker"])
