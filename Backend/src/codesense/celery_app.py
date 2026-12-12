import os

from celery import Celery

import codesense.config  # noqa: F401  (loads .env before the settings below)


celery_app = Celery(
    "codesense",
    broker=os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0"),
    backend=os.getenv("CELERY_RESULT_BACKEND", "redis://127.0.0.1:6379/1"),
    include=["codesense.tasks"],
)

celery_app.conf.update(
    accept_content=["json"],
    enable_utc=True,
    result_expires=3600,
    result_serializer="json",
    task_default_queue="codesense",
    task_serializer="json",
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_track_started=True,
    timezone="UTC",
    broker_connection_retry_on_startup=True,
)
