"""DB-side queue helpers for the orchestrator (Phase 2)."""
from datetime import datetime, timedelta, timezone

import models
from logging_setup import get_logger
import engine

logger = get_logger("job_queue")

MAX_AUTO_RETRIES = 2
AUTO_RETRY_DELAY_SECONDS = 300


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def clear_job_progress(job) -> None:
    job.progress_pct = None
    job.progress_speed = None
    job.progress_eta_s = None
    job.progress_fps = None
    job.progress_updated_at = None


def schedule_retry(job) -> None:
    try:
        count = int(job.retry_count or 0)
    except (TypeError, ValueError):
        count = 0
    job.retry_count = count
    if count < MAX_AUTO_RETRIES:
        job.next_retry_at = _utcnow() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
    else:
        job.next_retry_at = None


def requeue_retryable_failures(db) -> int:
    now = _utcnow()
    rows = db.query(models.MediaFile).filter(models.MediaFile.status == "failed").all()
    queued = 0
    for job in rows:
        try:
            count = int(job.retry_count or 0)
        except (TypeError, ValueError):
            count = 0
        if count >= MAX_AUTO_RETRIES:
            continue
        if job.next_retry_at is not None and job.next_retry_at > now:
            continue
        job.status = "queued"
        job.retry_count = count + 1
        job.next_retry_at = None
        clear_job_progress(job)
        queued += 1
    if queued:
        db.commit()
        logger.info("Auto-retrying %s failed job(s)", queued)
    return queued


def naming_config(db):
    enabled_row = (
        db.query(models.Setting).filter(models.Setting.key == "naming_enabled").first()
    )
    template_row = (
        db.query(models.Setting).filter(models.Setting.key == "naming_template").first()
    )
    enabled = bool(enabled_row and enabled_row.value == "1")
    template = (
        template_row.value
        if template_row and template_row.value
        else engine.DEFAULT_NAMING_TEMPLATE
    )
    return enabled, template
