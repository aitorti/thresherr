from fastapi import FastAPI, Request, Form, Depends, HTTPException, Query, Body
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi import APIRouter
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import and_, case, func, or_
from database import engine, SessionLocal, DB_PATH
import artwork
from scanner import get_video_metadata, apply_fresh_metadata, SUMMARY_FIELDS
from typing import Optional, Dict, List
from logging_setup import (
    TRACE,
    LOG_DIR,
    setup_logging,
    get_logger,
    get_log_level,
    set_log_level,
)
import i18n
import arr_sync
import arr_webhook
import naming
import metadata_cleanup
import backups
import health
import tasks
import compliance
import connect
import compat
import engine as job_engine
import job_queue
import language_detect

from settings import get_setting as _get_setting, set_setting as _set_setting

import models
import subprocess
import json
import os
import glob
import re
import time
import threading
import hmac
import secrets
import hashlib
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

APP_VERSION = "0.1.0"

# Process start time (naive UTC) for the System -> Status uptime display
APP_START_TIME = datetime.now(timezone.utc).replace(tzinfo=None)

# 1. Database setup
models.Base.metadata.create_all(bind=engine)

# 2. App & Templates initialization
app = FastAPI()
templates = Jinja2Templates(directory="templates")

# Subtitle codec labels: values in the DB/ffprobe are ffmpeg codec names
# (subrip); the UI shows user-friendly names (SRT). Handles comma lists.
SUBTITLE_CODEC_LABELS = {
    "subrip": "SRT", "srt": "SRT", "ass": "ASS", "ssa": "ASS",
    "vtt": "VTT", "webvtt": "VTT", "pgs": "PGS",
    "hdmv_pgs_subtitle": "PGS", "mov_text": "TX3G",
    "dvd_subtitle": "VobSub", "dvdsub": "VobSub", "none": "None",
}


def _sub_codec_label(value) -> str:
    """'subrip' -> 'SRT'; 'ass, hdmv_pgs_subtitle' -> 'ASS, PGS'."""
    if not value:
        return ""
    parts = []
    for raw in str(value).split(","):
        p = raw.strip()
        if not p:
            continue
        parts.append(SUBTITLE_CODEC_LABELS.get(p.lower(), p.upper()))
    return ", ".join(parts)


def _video_codec_label(value) -> str:
    """ffprobe codec -> *arr style label for the UI (h264 -> x264)."""
    if not value:
        return ""
    return naming.short_video_codec(value) or ""


def _audio_codec_label(value) -> str:
    """'eac3, ac3' -> 'EAC3, AC3' (the stored summary is a comma list)."""
    if not value:
        return ""
    parts = []
    for raw in str(value).split(","):
        p = raw.strip()
        if not p:
            continue
        parts.append(naming.short_audio_codec(p) or "")
    return ", ".join(parts)

# 2b. Logging (*arr-style: rolling files + SQLite table, System -> Logs)
setup_logging()
ui_logger = get_logger("ui")


# 2c. Request logging (visible in thresherr.trace.txt, like the *arr trace)
@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    duration_ms = (time.perf_counter() - start) * 1000
    get_logger("http").log(
        TRACE,
        "%s %s -> %s (%d ms)",
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    return response

# 3. Dependency to get DB session
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# -------------------------------------------------
# UI language + template rendering helper
# -------------------------------------------------

DATE_FORMATS = {
    "iso": "%Y-%m-%d",
    "eu": "%d/%m/%Y",
    "us": "%m/%d/%Y",
}
TIME_FORMATS = {
    "24": "%H:%M",
    "12": "%I:%M %p",
}


def _ui_language(db: Session) -> str:
    """UI language from settings; English when unset/invalid."""
    row = (
        db.query(models.Setting)
        .filter(models.Setting.key == "ui_language")
        .first()
    )
    if row and i18n.is_valid_language(row.value):
        return row.value
    return i18n.DEFAULT_LANGUAGE


def _make_fmt_dt(db: Session):
    """Return a fmt_dt(datetime) callable honouring Interface settings."""
    date_fmt = DATE_FORMATS.get(
        _get_setting(db, "date_format", "iso"), DATE_FORMATS["iso"]
    )
    time_fmt = TIME_FORMATS.get(
        _get_setting(db, "time_format", "24"), TIME_FORMATS["24"]
    )
    pattern = f"{date_fmt} {time_fmt}"

    def fmt_dt(dt):
        """Naive-UTC datetime -> Europe/Madrid with the configured pattern."""
        try:
            from zoneinfo import ZoneInfo
            from datetime import timezone as dt_timezone

            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=dt_timezone.utc)
            return dt.astimezone(ZoneInfo("Europe/Madrid")).strftime(pattern)
        except Exception:
            return dt.strftime(pattern)

    return fmt_dt


def render(request: Request, name: str, db: Session, **context) -> HTMLResponse:
    """
    Render a template with the *arr-style i18n helpers injected:
    - t(key, **kwargs): translate for the current UI language
    - lang: current language code
    - languages: available languages (code -> native name)
    - fmt_dt(datetime): date/time rendering per Interface settings
    """
    lang = _ui_language(db)
    context["t"] = i18n.translator(lang)
    context["lang"] = lang
    context["languages"] = i18n.LANGUAGES
    context["fmt_dt"] = _make_fmt_dt(db)
    context["sub_codec_label"] = _sub_codec_label
    context["video_codec_label"] = _video_codec_label
    context["audio_codec_label"] = _audio_codec_label
    context["current_user"] = _current_user(db, request)
    context["auth_enabled"] = _get_setting(db, "auth_enabled", "0") == "1"
    return templates.TemplateResponse(request=request, name=name, context=context)


# -------------------------------------------------
# UI Authentication (*arr style: Authentication: Forms)
# -------------------------------------------------

SESSION_COOKIE = "thresherr_session"
SESSION_DAYS = 30
_PBKDF2_ITERATIONS = 200_000


def hash_password(password: str) -> str:
    """PBKDF2-SHA256 with a random salt: 'salt$hex'."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), _PBKDF2_ITERATIONS
    )
    return f"{salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, expected = stored.split("$", 1)
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt.encode(), _PBKDF2_ITERATIONS
        )
        return hmac.compare_digest(digest.hex(), expected)
    except Exception:
        return False


def create_session(db: Session) -> str:
    """Create a session row and return its token."""
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(
        models.UserSession(
            token=token,
            created_at=now,
            expires_at=now + timedelta(days=SESSION_DAYS),
        )
    )
    db.commit()
    return token


def _current_user(db: Session, request: Request) -> str | None:
    """Username for the request session, or None (auth disabled or invalid)."""
    if _get_setting(db, "auth_enabled", "0") != "1":
        return None
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    row = (
        db.query(models.UserSession)
        .filter(models.UserSession.token == token)
        .first()
    )
    if not row:
        return None
    if row.expires_at < datetime.now(timezone.utc).replace(tzinfo=None):
        db.delete(row)
        db.commit()
        return None
    return _get_setting(db, "auth_username", "") or None


def delete_session(db: Session, token: str) -> None:
    row = (
        db.query(models.UserSession)
        .filter(models.UserSession.token == token)
        .first()
    )
    if row:
        db.delete(row)
        db.commit()


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """
    Enforce UI authentication when enabled (Settings -> General -> Security).

    Public: /login, /api/v1/* (API-key authenticated) and
    /api/webhooks/* (token authenticated). Everything else requires a
    valid session cookie; HTML requests are redirected to the login
    page, API requests get 401.
    """
    path = request.url.path
    if (
        path == "/login"
        or path.startswith("/api/v1")
        or path.startswith("/api/worker/")
        or path.startswith("/api/webhooks/")
    ):
        return await call_next(request)

    db = SessionLocal()
    try:
        if _get_setting(db, "auth_enabled", "0") == "1":
            token = request.cookies.get(SESSION_COOKIE)
            if _current_user(db, request) is None:
                if path.startswith("/api/"):
                    return JSONResponse(
                        {"detail": "Not authenticated"}, status_code=401
                    )
                return RedirectResponse(
                    url="/login?next=" + quote(path), status_code=303
                )
    finally:
        db.close()

    return await call_next(request)


# -------------------------------------------------
# Settings helpers (key/value table) — see settings.py
# -------------------------------------------------
# Local aliases keep existing call sites short while the implementation
# lives in a single shared module (settings.get_setting / set_setting).


def _recycle_stats(path: str) -> dict:
    """(count, size_mb) of files currently parked in the recycle bin."""
    count = 0
    total = 0
    if path and os.path.isdir(path):
        try:
            for entry in os.listdir(path):
                full = os.path.join(path, entry)
                if os.path.isfile(full):
                    count += 1
                    total += os.path.getsize(full)
        except OSError:
            pass
    return {"count": count, "size_mb": round(total / 1048576, 1)}


# -------------------------------------------------
# API Key (*arr-style, Settings -> General -> Security)
# -------------------------------------------------

def get_api_key(db: Session) -> str:
    """Current API key; auto-generated and persisted on first use."""
    row = (
        db.query(models.Setting)
        .filter(models.Setting.key == "api_key")
        .first()
    )
    if row and row.value:
        return row.value
    key = secrets.token_hex(16)
    db.add(models.Setting(key="api_key", value=key))
    db.commit()
    ui_logger.info("API key generated (first run)")
    return key


def reset_api_key(db: Session) -> str:
    """Generate and persist a fresh API key."""
    key = secrets.token_hex(16)
    row = (
        db.query(models.Setting)
        .filter(models.Setting.key == "api_key")
        .first()
    )
    if row:
        row.value = key
    else:
        db.add(models.Setting(key="api_key", value=key))
    db.commit()
    ui_logger.info("API key reset")
    return key


def require_api_key(request: Request, db: Session = Depends(get_db)) -> None:
    """
    Dependency for external API routes: header X-Api-Key or ?apikey=...
    Comparison is constant-time to avoid timing attacks.
    """
    provided = request.headers.get("X-Api-Key") or request.query_params.get("apikey")
    expected = get_api_key(db)
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


# External API (v1) — the seed for *arr-style integrations
api_v1 = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key)])

# -------------------------------------------------
# PHASE 2: WORKER AGENT API (HTTP pull workers)
# -------------------------------------------------
worker_api = APIRouter(prefix="/api/worker", tags=["worker"])

WORKER_LEASE_SECONDS = 180


def _worker_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _worker_capabilities(worker_row: models.Worker) -> dict:
    if not worker_row or not worker_row.capabilities:
        return {}
    try:
        data = json.loads(worker_row.capabilities)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _worker_path_mappings(worker_row: models.Worker) -> dict:
    caps = _worker_capabilities(worker_row)
    raw = caps.get("path_mappings")
    if not isinstance(raw, dict):
        return {}
    out = {}
    for src, dst in raw.items():
        if isinstance(src, str) and isinstance(dst, str) and src and dst:
            out[src.rstrip("/") or "/"] = dst.rstrip("/") or "/"
    return out


def _map_path(path, mappings: dict):
    if not path or not mappings:
        return path
    norm = str(path).replace("\\", "/")
    for src in sorted(mappings, key=len, reverse=True):
        if norm == src or norm.startswith(src + "/"):
            return mappings[src] + norm[len(src):]
    return path


def _map_path_back(path, mappings: dict):
    if not mappings:
        return path
    inverse = {dst: src for src, dst in mappings.items()}
    return _map_path(path, inverse)


def _requeue_expired_leases(db: Session) -> int:
    now = _worker_now()
    expired = (
        db.query(models.Job)
        .filter(
            models.Job.status.in_(("leased", "running")),
            models.Job.lease_expires_at.isnot(None),
            models.Job.lease_expires_at < now,
        )
        .all()
    )
    for job in expired:
        job.status = "expired"
        job.finished_at = now
        job.error = "lease expired"
        media = db.query(models.MediaFile).filter(models.MediaFile.id == job.media_file_id).first()
        if media and media.status == "processing":
            media.status = "queued"
            media.started_at = None
            media.progress_pct = None
            media.progress_speed = None
            media.progress_eta_s = None
            media.progress_fps = None
            media.progress_updated_at = None
        ui_logger.warning(
            "Worker lease expired: job id=%s media_id=%s", job.id, job.media_file_id
        )
    if expired:
        db.commit()
    return len(expired)


def _claim_next_worker_job(db: Session, worker_row: models.Worker) -> dict | None:
    _requeue_expired_leases(db)
    try:
        job_queue.requeue_retryable_failures(db)
    except Exception:
        db.rollback()
    for _ in range(3):
        media = (
            db.query(models.MediaFile)
            .options(joinedload(models.MediaFile.library).joinedload(models.Library.profile))
            .filter(models.MediaFile.status == "queued")
            .order_by(models.MediaFile.id.asc())
            .first()
        )
        if not media:
            return None
        now = _worker_now()
        updated = (
            db.query(models.MediaFile)
            .filter(models.MediaFile.id == media.id, models.MediaFile.status == "queued")
            .update(
                {models.MediaFile.status: "processing", models.MediaFile.started_at: now},
                synchronize_session=False,
            )
        )
        if updated != 1:
            db.rollback()
            continue
        db.commit()
        db.refresh(media)
        profile = media.library.profile if media.library is not None else None
        if profile is None:
            media.status = "failed"
            media.last_error = "No library profile"
            media.finished_at = now
            db.commit()
            continue
        try:
            caps = {}
            if worker_row.capabilities:
                try:
                    caps = json.loads(worker_row.capabilities) or {}
                except Exception:
                    caps = {}
            accel_info = caps.get("accel") if isinstance(caps, dict) else {}
            accel = accel_info.get("effective") if isinstance(accel_info, dict) else None
            inspection = job_engine.inspect_file(media)
            plan = job_engine.build_job_plan(media, profile, inspection, accel=accel)
        except Exception as exc:
            db.rollback()
            media = db.query(models.MediaFile).filter(models.MediaFile.id == media.id).first()
            if media:
                media.status = "failed"
                media.last_error = f"plan failed: {exc}"
                media.finished_at = _worker_now()
                db.commit()
            ui_logger.warning("Worker claim plan failed for media id=%s: %s", media.id if media else "?", exc)
            continue
        container_ext = compat.CONTAINER_EXT.get(plan.get("container") or "mkv", ".mkv")
        final_path = None
        recycle_enabled, recycle_path = False, None
        try:
            naming_enabled, naming_template = job_queue.naming_config(db)
            new_name = job_engine.naming_output_name(media, plan, inspection, naming_enabled, naming_template)
            directory = os.path.dirname(media.full_path)
            if new_name:
                final_path = naming.unique_dest_path(directory, new_name)
            else:
                stem = os.path.splitext(os.path.basename(media.full_path))[0]
                candidate = os.path.join(directory, f"{stem}{container_ext}")
                if os.path.abspath(candidate) == os.path.abspath(media.full_path):
                    final_path = media.full_path
                else:
                    final_path = naming.unique_dest_path(directory, f"{stem}{container_ext}")
            recycle_enabled, recycle_path, _ = tasks.recycle_config(db)
        except Exception as exc:
            ui_logger.warning("Worker claim naming failed for media id=%s: %s", media.id, exc)
            if media.full_path.lower().endswith(container_ext):
                final_path = media.full_path
            else:
                final_path = os.path.join(
                    os.path.dirname(media.full_path),
                    os.path.splitext(os.path.basename(media.full_path))[0] + container_ext,
                )
        path_mappings = _worker_path_mappings(worker_row)
        worker_plan = json.loads(json.dumps(plan))
        if isinstance(worker_plan.get("input"), dict):
            worker_plan["input"]["path"] = _map_path(media.full_path, path_mappings)
        job = models.Job(
            media_file_id=media.id,
            worker_id=worker_row.id,
            status="leased",
            plan_json=json.dumps(plan, indent=2),
            attempt=1,
            created_at=now,
            leased_at=now,
            lease_expires_at=now + timedelta(seconds=WORKER_LEASE_SECONDS),
        )
        media.job_plan = json.dumps(plan, indent=2)
        worker_row.last_seen = now
        worker_row.status = "busy"
        db.add(job)
        db.commit()
        db.refresh(job)
        return {
            "job_id": job.id,
            "media_id": media.id,
            "file_name": media.file_name,
            "input_path": _map_path(media.full_path, path_mappings),
            "temp_path": _map_path(media.library.temp_path if media.library else None, path_mappings),
            "output_path": _map_path(final_path, path_mappings),
            "output_container": plan.get("container"),
            "recycle": {
                "enabled": bool(recycle_enabled),
                "path": _map_path(recycle_path, path_mappings) if recycle_enabled else None,
            },
            "container": plan.get("container"),
            "lease_seconds": WORKER_LEASE_SECONDS,
            "lease_expires_at": job.lease_expires_at.isoformat() if job.lease_expires_at else None,
            "attempt": job.attempt,
            "job_plan": worker_plan,
            "path_mappings": path_mappings,
        }
    return None


def _hash_worker_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def require_worker(request: Request, db: Session = Depends(get_db)) -> models.Worker:
    token = request.headers.get("X-Worker-Token") or ""
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing worker token")
    worker = (
        db.query(models.Worker)
        .filter(models.Worker.token_hash == _hash_worker_token(token))
        .first()
    )
    if not worker or not worker.enabled:
        raise HTTPException(status_code=401, detail="Invalid worker token")
    return worker


@worker_api.post("/register")
def worker_register(
    payload: Optional[Dict] = Body(None),
    db: Session = Depends(get_db),
    _: None = Depends(require_api_key),
):
    """Register a worker using the global API key and issue its own token."""
    data = payload or {}
    name = str(data.get("name") or "worker").strip()[:100] or "worker"
    token = secrets.token_urlsafe(32)
    worker = models.Worker(
        worker_key=secrets.token_hex(8),
        name=name,
        token_hash=_hash_worker_token(token),
        version=str(data.get("version") or "")[:50] or None,
        capabilities=json.dumps(data.get("capabilities") or {}, ensure_ascii=False),
        metrics=json.dumps(data.get("metrics") or {}, ensure_ascii=False) if data.get("metrics") is not None else None,
        status="idle",
        last_seen=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(worker)
    db.commit()
    db.refresh(worker)
    ui_logger.info("Worker registered: id=%s name=%s key=%s", worker.id, worker.name, worker.worker_key)
    return {
        "worker_id": worker.id,
        "worker_key": worker.worker_key,
        "token": token,
        "heartbeat_interval": 10,
        "claim_wait_seconds": 25,
    }


@worker_api.post("/heartbeat")
def worker_heartbeat(
    payload: Optional[Dict] = Body(None),
    db: Session = Depends(get_db),
    worker: models.Worker = Depends(require_worker),
):
    data = payload or {}
    worker.last_seen = datetime.now(timezone.utc).replace(tzinfo=None)
    if data.get("status"):
        worker.status = str(data.get("status"))[:30]
    if data.get("version"):
        worker.version = str(data.get("version"))[:50]
    if data.get("capabilities") is not None:
        worker.capabilities = json.dumps(data.get("capabilities") or {}, ensure_ascii=False)
    if data.get("metrics") is not None:
        worker.metrics = json.dumps(data.get("metrics") or {}, ensure_ascii=False)
    active_job_id = data.get("active_job_id")
    if active_job_id is not None:
        job = (
            db.query(models.Job)
            .filter(models.Job.id == active_job_id, models.Job.worker_id == worker.id)
            .first()
        )
        if job and job.status in ("leased", "running"):
            job.lease_expires_at = worker.last_seen + timedelta(seconds=WORKER_LEASE_SECONDS)
    db.commit()
    return {"ok": True, "worker_id": worker.id, "server_time": worker.last_seen.isoformat()}


@worker_api.post("/claim")
def worker_claim(
    payload: Optional[Dict] = Body(None),
    wait: int = Query(25, ge=0, le=30),
    db: Session = Depends(get_db),
    worker: models.Worker = Depends(require_worker),
):
    """Long-poll for the next queued media job; returns 204 on timeout."""
    data = payload or {}
    wait_s = int(data.get("wait_seconds", wait) if data.get("wait_seconds") is not None else wait)
    wait_s = max(0, min(wait_s, 30))
    deadline = time.monotonic() + wait_s
    while True:
        if (_get_setting(db, "worker_paused", "0") or "0") != "1":
            job = _claim_next_worker_job(db, worker)
            if job:
                return job
        if time.monotonic() >= deadline:
            return Response(status_code=204)
        db.rollback()
        time.sleep(1.0)


@worker_api.post("/jobs/{job_id}/lease")
def worker_lease(
    job_id: int,
    db: Session = Depends(get_db),
    worker: models.Worker = Depends(require_worker),
):
    job = (
        db.query(models.Job)
        .filter(models.Job.id == job_id, models.Job.worker_id == worker.id)
        .first()
    )
    if not job or job.status not in ("leased", "running"):
        raise HTTPException(status_code=404, detail="Job not found or not active")
    now = _worker_now()
    if job.status == "leased":
        job.status = "running"
        job.started_at = now
    job.lease_expires_at = now + timedelta(seconds=WORKER_LEASE_SECONDS)
    worker.last_seen = now
    db.commit()
    return {"ok": True, "job_id": job.id, "lease_expires_at": job.lease_expires_at.isoformat()}


def _job_for_worker(db: Session, job_id: int, worker_row: models.Worker) -> models.Job:
    job = (
        db.query(models.Job)
        .filter(models.Job.id == job_id, models.Job.worker_id == worker_row.id)
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status not in ("leased", "running"):
        raise HTTPException(status_code=409, detail=f"Job is {job.status}")
    return job


def _clear_progress(media: models.MediaFile) -> None:
    media.progress_pct = None
    media.progress_speed = None
    media.progress_eta_s = None
    media.progress_fps = None
    media.progress_updated_at = None


@worker_api.post("/jobs/{job_id}/progress")
def worker_progress(
    job_id: int,
    payload: Optional[Dict] = Body(None),
    db: Session = Depends(get_db),
    worker_row: models.Worker = Depends(require_worker),
):
    job = _job_for_worker(db, job_id, worker_row)
    media = db.query(models.MediaFile).filter(models.MediaFile.id == job.media_file_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")
    data = payload or {}
    now = _worker_now()
    if job.status == "leased":
        job.status = "running"
        job.started_at = now
    job.lease_expires_at = now + timedelta(seconds=WORKER_LEASE_SECONDS)
    worker_row.last_seen = now
    media.progress_pct = data.get("pct", data.get("progress_pct"))
    media.progress_speed = data.get("speed", data.get("progress_speed"))
    media.progress_eta_s = data.get("eta_s", data.get("progress_eta_s"))
    media.progress_fps = data.get("fps", data.get("progress_fps"))
    media.progress_updated_at = now
    db.commit()
    return {"ok": True, "lease_expires_at": job.lease_expires_at.isoformat()}


@worker_api.post("/jobs/{job_id}/complete")
def worker_complete(
    job_id: int,
    payload: Optional[Dict] = Body(None),
    db: Session = Depends(get_db),
    worker_row: models.Worker = Depends(require_worker),
):
    job = _job_for_worker(db, job_id, worker_row)
    media = db.query(models.MediaFile).filter(models.MediaFile.id == job.media_file_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")
    data = payload or {}
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else data
    now = _worker_now()
    verification = data.get("verification") or "ok"
    if verification != "ok":
        raise HTTPException(status_code=409, detail="Use /fail for a failed verification")

    for field in (
        "video_codec", "resolution", "video_bitrate", "audio_codec",
        "audio_languages", "subtitle_codec", "subtitle_languages",
        "subtitle_types", "metadata_spam",
    ):
        if field in meta:
            setattr(media, field, meta.get(field))

    path_mappings = _worker_path_mappings(worker_row)
    raw_final_path = data.get("final_path") or data.get("output_path") or media.full_path
    final_path = _map_path_back(raw_final_path, path_mappings)
    media.full_path = final_path
    media.file_name = data.get("file_name") or os.path.basename(final_path)
    media.summary_version = getattr(job_engine, "SUMMARY_VERSION", media.summary_version)
    media.status = "completed"
    if data.get("size_final") is not None:
        media.size_final = data.get("size_final")
    if data.get("observed_mtime") is not None:
        media.observed_mtime = data.get("observed_mtime")
    if data.get("warnings") is not None:
        media.warnings = data.get("warnings")
    media.stream_overrides = None
    media.retry_count = 0
    media.next_retry_at = None
    media.last_error = None
    media.finished_at = now
    _clear_progress(media)

    job.status = "completed"
    job.result_json = json.dumps(data, ensure_ascii=False)
    job.error = None
    job.finished_at = now
    worker_row.last_seen = now
    worker_row.status = "idle"

    db.add(models.JobHistory(
        media_file_id=media.id,
        file_name=media.file_name,
        status="completed",
        started_at=job.started_at or media.started_at,
        finished_at=now,
        verification_result=verification,
        last_error=None,
        job_plan=job.plan_json,
        size_original=media.size_original,
        size_final=media.size_final,
        output_path=media.full_path,
    ))
    db.commit()
    ui_logger.info("Worker completed job id=%s media id=%s", job.id, media.id)
    return {"ok": True}


@worker_api.post("/jobs/{job_id}/fail")
def worker_fail(
    job_id: int,
    payload: Optional[Dict] = Body(None),
    db: Session = Depends(get_db),
    worker_row: models.Worker = Depends(require_worker),
):
    job = _job_for_worker(db, job_id, worker_row)
    media = db.query(models.MediaFile).filter(models.MediaFile.id == job.media_file_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")
    data = payload or {}
    now = _worker_now()
    error = str(data.get("error") or data.get("last_error") or "worker failed")
    verification = str(data.get("verification") or "failed")

    media.status = "failed"
    media.last_error = error
    media.verification_result = verification
    media.finished_at = now
    if data.get("warnings") is not None:
        media.warnings = data.get("warnings")
    _clear_progress(media)
    try:
        job_queue.schedule_retry(media)
    except Exception:
        pass

    job.status = "failed"
    job.error = error
    job.result_json = json.dumps(data, ensure_ascii=False)
    job.finished_at = now
    worker_row.last_seen = now
    worker_row.status = "idle"

    db.add(models.JobHistory(
        media_file_id=media.id,
        file_name=media.file_name,
        status="failed",
        started_at=job.started_at or media.started_at,
        finished_at=now,
        verification_result=verification,
        last_error=error,
        job_plan=job.plan_json,
        size_original=media.size_original,
        size_final=media.size_final,
        output_path=media.full_path,
    ))
    db.commit()
    ui_logger.warning("Worker failed job id=%s media id=%s: %s", job.id, media.id, error)
    return {"ok": True}


app.include_router(worker_api)



@api_v1.get("/system/status")
async def api_system_status(db: Session = Depends(get_db)):
    """Full status: versions, uptime, DB, worker, storage and health."""
    uptime_seconds = (
        datetime.now(timezone.utc).replace(tzinfo=None) - APP_START_TIME
    ).total_seconds()
    return {
        "app": "thresherr",
        "version": APP_VERSION,
        "python": health.python_version(),
        "sqlite": health.sqlite_version(),
        "uptime_seconds": round(uptime_seconds),
        "db": health.db_info(DB_PATH),
        "worker": health.worker_state(db),
        "storage": health.storage_info(),
        "health": health.run_health_checks(db, DB_PATH),
        "stats": compute_global_stats(db),
    }


@api_v1.get("/health")
async def api_health(db: Session = Depends(get_db)):
    """Health checks (problems only, *arr style). Empty = all good."""
    return {"health": health.run_health_checks(db, DB_PATH)}


@api_v1.get("/system/tasks")
async def api_list_tasks(db: Session = Depends(get_db)):
    """Scheduled tasks state (interval, last run, result)."""
    return {
        "tasks": {
            tasks.TASK_SCAN: tasks.scan_state(db),
            tasks.TASK_RECYCLE: tasks.recycle_state(db),
            tasks.TASK_BACKUP: tasks.backup_state(db),
        }
    }


@api_v1.post("/system/tasks/{task}/execute")
async def api_execute_task(task: str, db: Session = Depends(get_db)):
    """Execute a task right now (scan | recycle | backup).

    Scans are started in the background (the endpoint returns immediately
    with started=true); recycle and backup run inline as before.
    """
    if task == tasks.TASK_SCAN:
        started = _start_scan_background()
        return {"started": started}
    if task == tasks.TASK_RECYCLE:
        return tasks.run_recycle_cleanup(db)
    if task == tasks.TASK_BACKUP:
        try:
            out = _run_backup_now(db)
            out["result"] = f"backup created: {os.path.basename(out['path'])}"
            return out
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Backup failed: {exc}")
    raise HTTPException(status_code=404, detail="Unknown task")


@api_v1.get("/system/backups")
async def api_list_backups():
    """List available backups (newest first)."""
    return {"backups": backups.list_backups(backups.BACKUP_DIR)}


@api_v1.post("/system/backups")
async def api_create_backup(db: Session = Depends(get_db)):
    """Create a backup right now (manual/on-demand, e.g. from a cron)."""
    try:
        path = backups.create_backup(DB_PATH, backups.BACKUP_DIR)
        try:
            retention = int(_get_setting(db, "backup_retention", "7") or "7")
        except ValueError:
            retention = 7
        removed = backups.enforce_retention(backups.BACKUP_DIR, retention)
        ui_logger.info(
            "API backup created: %s (retention removed %s)",
            os.path.basename(path),
            removed,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Backup failed: {exc}")
    return {"id": os.path.basename(path), "path": path}


@api_v1.delete("/system/backups/{name}")
async def api_delete_backup(name: str):
    """Delete a backup by file name."""
    if not backups.delete_backup(backups.BACKUP_DIR, name):
        raise HTTPException(status_code=404, detail="Backup not found")
    ui_logger.info("API backup deleted: %s", name)
    return {"deleted": name}


# --- Connect (notifications) ---

@api_v1.get("/connect")
def api_connect_list(db: Session = Depends(get_db)):
    """List connections (System -> Connect)."""
    return [connect.serialize(c) for c in connect.list_connections(db)]


@api_v1.post("/connect")
async def api_connect_save(request: Request, db: Session = Depends(get_db)):
    """Create or update a connection.
    JSON body: {id?, name, kind, enabled, events: [...], config: {...}}
    """
    data = await request.json()
    name = str(data.get("name") or "").strip()
    kind = str(data.get("kind") or "")
    events = data.get("events") or []
    config = data.get("config") or {}
    raw_id = str(data.get("id") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if kind not in connect.KINDS:
        raise HTTPException(
            status_code=400,
            detail="kind must be one of: telegram, webhook, script",
        )
    if not isinstance(events, list) or not events:
        raise HTTPException(status_code=400, detail="at least one event is required")
    if not isinstance(config, dict):
        config = {}
    conn_id = int(raw_id) if raw_id.isdigit() else None
    conn = connect.save_connection(
        db,
        conn_id=conn_id,
        name=name,
        kind=kind,
        enabled=bool(data.get("enabled", True)),
        events=[str(e) for e in events],
        config=config,
    )
    db.commit()
    ui_logger.info("API connect saved: id=%s (%s, %s)", conn.id, name, kind)
    return connect.serialize(conn)


@api_v1.delete("/connect/{conn_id}")
def api_connect_delete(conn_id: int, db: Session = Depends(get_db)):
    if not connect.delete_connection(db, conn_id):
        raise HTTPException(status_code=404, detail="Connection not found")
    db.commit()
    ui_logger.info("API connect deleted: id=%s", conn_id)
    return {"deleted": conn_id}


@api_v1.post("/connect/{conn_id}/test")
def api_connect_test(conn_id: int, db: Session = Depends(get_db)):
    result = connect.test_connection(db, conn_id)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


app.include_router(api_v1)


# -------------------------------------------------
# Inbound webhooks (*arr -> Thresherr)
# -------------------------------------------------
# Radarr/Sonarr have no custom webhook headers: the secret rides in
# the URL and is compared in constant time. The path is public in the
# auth middleware so a bad token is the ONLY thing that yields 401.

@app.post("/api/webhooks/arr/{token}")
async def arr_rename_webhook(
    token: str, request: Request, db: Session = Depends(get_db)
):
    """Inbound *arr Rename webhook: re-link the row at once."""
    if not arr_webhook.token_matches(db, token):
        raise HTTPException(status_code=401, detail="Invalid webhook token")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    result = await run_in_threadpool(
        arr_webhook.handle_rename, db, payload
    )
    return JSONResponse(result)

# --- LOADING GLOBAL STATISTICS ---

SORT_FIELDS = ("title", "year", "size", "status", "library", "resolution")
VIEWS = ("table", "posters", "overview")

def compute_global_stats(db: Session) -> dict:
    """
    Compute global storage statistics used by the UI.

    Centralized to keep all templates dynamic (e.g., sidebar cards).
    One conditional-aggregate query instead of four separate SUMs: this runs
    on every page render and on the dashboard stats poller.
    """
    row = (
        db.query(
            func.coalesce(func.sum(models.MediaFile.size_original), 0).label("total_orig"),
            func.coalesce(
                func.sum(case((models.MediaFile.status == "completed",
                               models.MediaFile.size_original), else_=0)), 0
            ).label("done_orig"),
            func.coalesce(
                func.sum(case((models.MediaFile.status == "completed",
                               models.MediaFile.size_final), else_=0)), 0
            ).label("done_final"),
        )
        .one()
    )
    total_orig = row.total_orig or 0
    total_done_orig = row.done_orig or 0
    total_done_final = row.done_final or 0

    savings = total_done_orig - total_done_final
    savings_pct = (savings / total_done_orig * 100) if total_done_orig > 0 else 0

    return {
        "total_gb": round(total_orig / (1024**3), 2),
        "processed_orig_gb": round(total_done_orig / (1024**3), 2),
        "processed_final_gb": round(total_done_final / (1024**3), 2),
        "savings_gb": round(savings / (1024**3), 2),
        "savings_pct": round(savings_pct, 1),
        # What the library occupies now: every monitored byte minus what
        # the completed re-encodes saved. From raw byte totals, rounded once.
        "after_gb": round((total_orig - savings) / (1024**3), 2),
    }

# 4. Routes

@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    q: str = "",
    view: str = "table",
    sort: str = "title",
    dir: str = "asc",
    status: str = "all",
    library: str = "",
    quality: str = "",
    audio: str = "",
    subs: str = "",
    spam: str = "",
    page: int = 1,
    per_page: str = "20",
    db: Session = Depends(get_db),
):
    """Monitored media files — Radarr-style: view toggle, sorting, filters."""
    stats = compute_global_stats(db)

    # Sanitize view/sort/dir
    if view not in VIEWS:
        view = "table"
    if sort not in SORT_FIELDS:
        sort = "title"
    if dir not in ("asc", "desc"):
        dir = "asc"

    query = db.query(models.MediaFile).options(
        joinedload(models.MediaFile.library).joinedload(models.Library.profile)
    )
    if q:
        query = query.filter(models.MediaFile.file_name.ilike(f"%{q}%"))
    if library:
        query = query.filter(models.MediaFile.library_id == int(library))
    if quality:
        query = query.filter(models.MediaFile.resolution == quality)
    if audio:
        query = query.filter(models.MediaFile.audio_languages.ilike(f"%{audio}%"))
    if subs:
        query = query.filter(models.MediaFile.subtitle_languages.ilike(f"%{subs}%"))
    if spam == "with":
        query = query.filter(
            models.MediaFile.metadata_spam.isnot(None),
            models.MediaFile.metadata_spam != "",
            models.MediaFile.metadata_spam != "[]",
        )
    elif spam == "without":
        query = query.filter(
            or_(
                models.MediaFile.metadata_spam.is_(None),
                models.MediaFile.metadata_spam == "",
                models.MediaFile.metadata_spam == "[]",
            )
        )

    def _prepare(mf):
        mf.has_stream_overrides = mf.stream_overrides is not None
        mf.year = naming.extract_year(mf.file_name)
        _set_display_languages(mf)
        # Effective state: a file that already matches the profile (processed
        # or not) IS 'completed' — COMPLETED means profile-compliant.
        mf.profile_compliant = (
            mf.status in ("pending", "completed")
            and mf.library is not None
            and mf.library.profile is not None
            and compliance.compliance_from_summary(mf, mf.library.profile)
        )
        mf.effective_status = "completed" if mf.profile_compliant else mf.status
        return mf

    # Server-side pagination. "all" (or <= 0) means no limit.
    if per_page == "all":
        page_size = None
    else:
        try:
            page_size = int(per_page)
        except (TypeError, ValueError):
            page_size = 20
        if page_size <= 0:
            page_size = None
        else:
            page_size = min(page_size, 500)
            per_page = str(page_size)

    def _sort_key(f):
        if sort == "title":
            return (f.file_name or "").lower()
        if sort == "year":
            return f.year or ""
        if sort == "size":
            return f.size_original or 0
        if sort == "status":
            return f.effective_status
        if sort == "library":
            return f.library.name.lower() if f.library else ""
        if sort == "resolution":
            return f.resolution or ""
        return (f.file_name or "").lower()

    sql_sort = sort in ("title", "size", "library", "resolution")
    if status == "all" and sql_sort:
        total_count = query.count()
        page = max(1, int(page or 1))
        if page_size is None:
            page, total_pages = 1, 1
        else:
            total_pages = max(1, (total_count + page_size - 1) // page_size)
            page = min(page, total_pages)
        if sort == "title":
            order_expr = func.lower(models.MediaFile.file_name)
        elif sort == "size":
            order_expr = func.coalesce(models.MediaFile.size_original, 0)
        elif sort == "resolution":
            order_expr = func.coalesce(models.MediaFile.resolution, "")
        else:
            query = query.join(models.Library, models.MediaFile.library_id == models.Library.id)
            order_expr = func.lower(models.Library.name)
        query = query.order_by(
            order_expr.desc() if dir == "desc" else order_expr.asc(),
            models.MediaFile.id.desc(),
        )
        if page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        media_files = [_prepare(mf) for mf in query.all()]
    else:
        media_files = [_prepare(mf) for mf in query.order_by(models.MediaFile.id.desc()).all()]
        # Status filter uses the EFFECTIVE state (compliant pending files show
        # up under Completed, not Pending)
        if status != "all":
            media_files = [mf for mf in media_files if mf.effective_status == status]
        media_files.sort(key=_sort_key, reverse=(dir == "desc"))
        total_count = len(media_files)
        page = max(1, int(page or 1))
        if page_size is None:
            page, total_pages = 1, 1
        else:
            total_pages = max(1, (total_count + page_size - 1) // page_size)
            page = min(page, total_pages)
            start = (page - 1) * page_size
            media_files = media_files[start:start + page_size]

    from urllib.parse import urlencode
    base_qs = urlencode({k: v for k, v in {
        "q": q, "view": view, "sort": sort, "dir": dir, "status": status,
        "library": library, "quality": quality, "audio": audio, "subs": subs,
        "spam": spam, "per_page": per_page,
    }.items() if v not in ("", None)})

    # Filter options (derived from real data)
    libraries = db.query(models.Library).order_by(models.Library.name).all()
    resolutions = sorted(
        {
            r[0]
            for r in db.query(models.MediaFile.resolution).distinct().all()
            if r[0]
        }
    )
    audio_langs = sorted(
        {
            lang.strip()
            for row in db.query(models.MediaFile.audio_languages).distinct().all()
            if row[0]
            for lang in row[0].split(",")
        }
    )
    sub_langs = sorted(
        {
            lang.strip()
            for row in db.query(models.MediaFile.subtitle_languages).distinct().all()
            if row[0]
            for lang in row[0].split(",")
        }
    )

    return render(
        request=request,
        name="dashboard.html",
        poster_versions=artwork.cached_posters(),
        db=db,
        **stats,
        media_files=media_files,
        total_count=total_count,
        page=page,
        total_pages=total_pages,
        per_page=per_page,
        base_qs=base_qs,
        q=q,
        view=view,
        sort=sort,
        dir=dir,
        status=status,
        library=library,
        quality=quality,
        audio=audio,
        subs=subs,
        spam=spam,
        libraries=libraries,
        resolutions=resolutions,
        audio_langs=audio_langs,
        sub_langs=sub_langs,
    )


# --- WORKGIN WITH PROFILES ---

def _profile_matrix() -> dict:
    """Compat matrix for the profile form (dynamic option filtering)."""
    return {
        c: {
            "video": list(compat.CONTAINER_VIDEO[c]),
            "audio": list(compat.CONTAINER_AUDIO[c]),
            "subtitle": list(compat.CONTAINER_SUBTITLE[c].keys()),
            "hint": compat.CONTAINER_HINTS.get(c, ""),
        }
        for c in compat.CONTAINERS
    }


def _profile_validation_problems(name: str, container: str, video_codec: str,
                                 audio_codec: str, subtitle_codec: str) -> list[str]:
    problems = []
    if not (name or "").strip():
        problems.append("profile name is required")
    problems += compat.incompatible_reasons(
        container, video_codec, audio_codec, subtitle_codec
    )
    return problems


@app.get("/profiles", response_class=HTMLResponse)
def get_profiles(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    profiles = db.query(models.Profile).all()
    return render(
        request=request,
        name="profiles.html",
        db=db,
        **stats,
        profiles=profiles,
        matrix=_profile_matrix(),
        editing=None,
    )


@app.post("/profiles")
def create_profile(
    name: str = Form(...),
    video_codec: str = Form(...),
    container: str = Form(...),
    video_max_res: int = Form(...),
    video_max_bitrate: int = Form(...),
    audio_codec: str = Form(...),
    audio_def_language: str = Form(None),
    audio_languages: str = Form(None),
    subtitle_codec: str = Form(...),
    subtitle_def_language: str = Form(None),
    subtitle_languages: str = Form(None),
    subtitle_types: List[str] = Form(default=[]),
    db: Session = Depends(get_db)
):
    problems = _profile_validation_problems(
        name, container, video_codec, audio_codec, subtitle_codec
    )
    if problems:
        return RedirectResponse(
            url=f"/profiles?msg={quote('; '.join(problems))}&mtype=error",
            status_code=303,
        )

    new_profile = models.Profile(
        name=name, video_codec=video_codec, container=container,
        video_max_res=video_max_res, video_max_bitrate=video_max_bitrate,
        audio_codec=audio_codec, audio_def_language=audio_def_language,
        audio_languages=audio_languages, subtitle_codec=subtitle_codec,
        subtitle_def_language=subtitle_def_language, subtitle_languages=subtitle_languages,
        subtitle_types=",".join(subtitle_types)
    )
    db.add(new_profile)
    db.commit()
    ui_logger.debug("Profile created: %s", name)
    return RedirectResponse(url="/profiles", status_code=303)

@app.get("/profiles/{profile_id}/edit", response_class=HTMLResponse)
def edit_profile_page(profile_id: int, request: Request,
                            db: Session = Depends(get_db)):
    """Edit form for an existing profile (same page, pre-filled)."""
    profile = (
        db.query(models.Profile).filter(models.Profile.id == profile_id).first()
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    stats = compute_global_stats(db)
    profiles = db.query(models.Profile).all()
    return render(
        request=request,
        name="profiles.html",
        db=db,
        **stats,
        profiles=profiles,
        matrix=_profile_matrix(),
        editing=profile,
    )


@app.post("/profiles/{profile_id}/edit")
def update_profile(
    profile_id: int,
    name: str = Form(...),
    video_codec: str = Form(...),
    container: str = Form(...),
    video_max_res: int = Form(...),
    video_max_bitrate: int = Form(...),
    audio_codec: str = Form(...),
    audio_def_language: str = Form(None),
    audio_languages: str = Form(None),
    subtitle_codec: str = Form(...),
    subtitle_def_language: str = Form(None),
    subtitle_languages: str = Form(None),
    subtitle_types: List[str] = Form(default=[]),
    db: Session = Depends(get_db),
):
    profile = (
        db.query(models.Profile).filter(models.Profile.id == profile_id).first()
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    problems = _profile_validation_problems(
        name, container, video_codec, audio_codec, subtitle_codec
    )
    if problems:
        return RedirectResponse(
            url=(
                f"/profiles/{profile_id}/edit"
                f"?msg={quote('; '.join(problems))}&mtype=error"
            ),
            status_code=303,
        )

    profile.name = name
    profile.video_codec = video_codec
    profile.container = container
    profile.video_max_res = video_max_res
    profile.video_max_bitrate = video_max_bitrate
    profile.audio_codec = audio_codec
    profile.audio_def_language = audio_def_language
    profile.audio_languages = audio_languages
    profile.subtitle_codec = subtitle_codec
    profile.subtitle_def_language = subtitle_def_language
    profile.subtitle_languages = subtitle_languages
    profile.subtitle_types = ",".join(subtitle_types)
    db.commit()
    ui_logger.info("Profile updated: id=%s (%s)", profile.id, profile.name)
    return RedirectResponse(
        url="/profiles?msg=Profile%20updated&mtype=success", status_code=303
    )


# --- WORKGIN WITH LIBRARIES ---

@app.get("/posters/{media_id}.jpg")
def media_poster(media_id: int, db: Session = Depends(get_db)):
    """Serve the local poster, building the cached copy on first request.

    Sync on purpose: FastAPI runs sync routes in its thread pool, so the Pillow
    work (and the read from the library, often a network share) never blocks
    the UI event loop. Nothing is downloaded from the internet here.
    """
    media = (
        db.query(models.MediaFile)
        .filter(models.MediaFile.id == media_id)
        .first()
    )
    # ensure_poster() also decides whether the cached copy is still up to date,
    # so it must run on EVERY request, not only when the file is missing.
    if media is None or not artwork.ensure_poster(media, media.library):
        raise HTTPException(status_code=404, detail="no poster")
    return FileResponse(
        artwork.poster_cache_path(media_id), media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/libraries", response_class=HTMLResponse)
def get_libraries(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    libraries = db.query(models.Library).all()
    profiles = db.query(models.Profile).all()
    return render(
        request=request,
        name="libraries.html",
        db=db,
        **stats,
        libraries=libraries,
        profiles=profiles,
    )

@app.post("/libraries")
def add_library(
    name: str = Form(...),
    media_path: str = Form(...),
    temp_path: str = Form(...),
    profile_id: int = Form(...),
    db: Session = Depends(get_db)
):
    new_library = models.Library(
        name=name,
        media_path=media_path,
        temp_path=temp_path,
        profile_id=profile_id
    )
    db.add(new_library)
    db.commit()
    ui_logger.debug("Library added: %s (%s)", name, media_path)
    return RedirectResponse(url="/libraries", status_code=303)

# --- WORKING WITH QUEUED FILES ---

@app.get("/queue", include_in_schema=False)
def queue_redirect():
    """Legacy /queue -> Activities -> Queue."""
    return RedirectResponse(url="/activities/queue", status_code=303)


@app.get("/activities/queue", response_class=HTMLResponse)
def get_queue(
    request: Request,
    status: str = "all",
    page: int = 1,
    per_page: str = "20",
    db: Session = Depends(get_db),
):
    """Activity -> Queue: one table with status tabs, *arr style."""
    stats = compute_global_stats(db)

    valid = {"all", "pending", "queued", "processing", "completed"}
    if status not in valid:
        status = "all"

    # Load the active states and compute the EFFECTIVE state (a file that
    # already matches the profile counts as completed)
    entries = (
        db.query(models.MediaFile)
        .options(
            joinedload(models.MediaFile.library).joinedload(models.Library.profile)
        )
        .filter(
            models.MediaFile.status.in_(("pending", "queued", "processing", "completed"))
        )
        .order_by(models.MediaFile.id.desc())
        .all()
    )
    counts = {"pending": 0, "queued": 0, "processing": 0, "completed": 0}
    for mf in entries:
        _set_display_languages(mf)
        mf.profile_compliant = (
            mf.status in ("pending", "completed")
            and mf.library is not None
            and mf.library.profile is not None
            and compliance.compliance_from_summary(mf, mf.library.profile)
        )
        mf.effective_status = "completed" if mf.profile_compliant else mf.status
        if mf.effective_status in counts:
            counts[mf.effective_status] += 1
    counts["all"] = sum(counts.values())

    if status != "all":
        entries = [mf for mf in entries if mf.effective_status == status]

    # Server-side pagination. "all" (or <= 0) means no limit.
    if per_page == "all":
        page_size = None
    else:
        try:
            page_size = int(per_page)
        except (TypeError, ValueError):
            page_size = 20
        if page_size <= 0:
            page_size = None
        else:
            page_size = min(page_size, 500)
            per_page = str(page_size)
    total_count = len(entries)
    page = max(1, int(page or 1))
    if page_size is None:
        page, total_pages = 1, 1
    else:
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        page = min(page, total_pages)
        start = (page - 1) * page_size
        entries = entries[start:start + page_size]

    from urllib.parse import urlencode
    base_qs = urlencode({k: v for k, v in {"status": status, "per_page": per_page}.items()
                         if v not in ("", None)})

    return render(
        request=request,
        name="queue.html",
        db=db,
        **stats,
        entries=entries,
        counts=counts,
        status=status,
        total_count=total_count,
        page=page,
        total_pages=total_pages,
        per_page=per_page,
        base_qs=base_qs,
        q="", view="", sort="", dir="", library="", quality="", audio="", subs="",
    )


@app.get("/activities/history", response_class=HTMLResponse)
def activity_history(
    request: Request,
    status: str = "all",
    q: str = "",
    page: int = 1,
    per_page: str = "20",
    db: Session = Depends(get_db),
):
    """Activity -> History: processed files (completed/failed)."""
    stats = compute_global_stats(db)

    query = db.query(models.MediaFile).filter(
        models.MediaFile.status.in_(("completed", "failed"))
    )
    if status == "completed":
        query = query.filter(models.MediaFile.status == "completed")
    elif status == "failed":
        query = query.filter(models.MediaFile.status == "failed")
    if q:
        query = query.filter(models.MediaFile.file_name.ilike(f"%{q}%"))

    if per_page == "all":
        page_size = None
    else:
        try:
            page_size = int(per_page)
        except (TypeError, ValueError):
            page_size = 20
        if page_size <= 0:
            page_size = None
        else:
            page_size = min(page_size, 500)
            per_page = str(page_size)

    total_count = query.count()
    page = max(1, int(page or 1))
    if page_size is None:
        page, total_pages = 1, 1
    else:
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        page = min(page, total_pages)

    entries_q = query.order_by(models.MediaFile.finished_at.desc())
    if page_size is not None:
        entries_q = entries_q.offset((page - 1) * page_size).limit(page_size)
    entries = entries_q.all()

    from urllib.parse import urlencode
    base_qs = urlencode({k: v for k, v in {"status": status, "q": q, "per_page": per_page}.items()
                         if v not in ("", None)})

    is_hx = request.headers.get("HX-Request") == "true"
    template_name = "_history_panel.html" if is_hx else "activities_history.html"

    return render(
        request=request,
        name=template_name,
        db=db,
        **stats,
        entries=entries,
        status=status,
        q=q,
        total_count=total_count,
        page=page,
        total_pages=total_pages,
        per_page=per_page,
        base_qs=base_qs,
        view="", sort="", dir="", library="", quality="", audio="", subs="",
    )


# -------------------------------------------------
# BACKGROUND SCAN (non-blocking)
# -------------------------------------------------
# Scanning a big NAS/CIFS library takes minutes. Running it inline in a
# request handler freezes the whole UI (single event loop), so scans are
# started in a daemon thread with their own DB session. The 'scan_running'
# setting is the cross-process lock shared with the worker.

_scan_launch_lock = threading.Lock()
_refresh_meta_lock = threading.Lock()
_refresh_meta_inflight: set[int] = set()


def _start_scan_background() -> bool:
    """
    Launch a library scan in a background daemon thread.

    Returns True when a scan was started, False when one is already
    running (checked with a dedicated session; run_scan re-checks the
    setting inside the thread, so a worker scan can never overlap).
    """
    with _scan_launch_lock:
        check_db = SessionLocal()
        try:
            if _get_setting(check_db, "scan_running", "0") == "1":
                return False
        finally:
            check_db.close()

        def _run() -> None:
            db = SessionLocal()
            try:
                def _progress(done: int, total: int) -> None:
                    # Persist live progress for the System -> Tasks poller.
                    try:
                        _set_setting(db, "scan_progress_done", str(done))
                        _set_setting(db, "scan_progress_total", str(total))
                        db.commit()
                    except Exception:
                        ui_logger.exception("Failed to persist scan progress")

                out = tasks.run_scan(db, progress=_progress)
                ui_logger.info("Background scan finished: %s", out.get("result"))
            except Exception:
                ui_logger.exception("Background scan crashed")
            finally:
                db.close()

        threading.Thread(
            target=_run, name="thresherr-scan", daemon=True
        ).start()
        return True


@app.get("/system/tasks/scan/status", response_class=HTMLResponse)
def scan_status_fragment(request: Request, db: Session = Depends(get_db)):
    """HTMX fragment: live scan progress (polled by System -> Tasks)."""
    return render(
        request=request,
        name="_scan_status.html",
        db=db,
        scan_state=tasks.scan_state(db),
    )


@app.get("/scan")
def manual_scan(request: Request):
    started = _start_scan_background()
    ui_logger.info(
        "Manual scan %s",
        "started in background" if started else "skipped (already running)",
    )
    return RedirectResponse(
        url=request.headers.get("referer", "/"), status_code=303
    )

# --- DELETE PROFILES & LIBRARIES ---

@app.post("/profiles/{profile_id}/delete")
def delete_profile(profile_id: int, db: Session = Depends(get_db)):
    profile = db.query(models.Profile).filter(models.Profile.id == profile_id).first()
    if profile:
        db.delete(profile)
        db.commit()
        ui_logger.info("Profile deleted: id=%s (%s)", profile_id, profile.name)
    return RedirectResponse(url="/profiles", status_code=303)

@app.post("/libraries/{library_id}/delete")
def delete_library(library_id: int, db: Session = Depends(get_db)):
    library = db.query(models.Library).filter(models.Library.id == library_id).first()
    if library:
        db.delete(library)
        db.commit()
        ui_logger.info("Library deleted: id=%s (%s)", library_id, library.name)
    return RedirectResponse(url="/libraries", status_code=303)

# --- WORKING WITH JOB QUEUE ---

def _compliant_with_fresh_probe(media) -> bool:
    """True when the file already matches the profile (fresh ffprobe)."""
    try:
        inspection = job_engine.inspect_file(media)
    except Exception:
        return False
    if not inspection:
        return False
    return compliance.compliance_from_inspection(
        media, inspection, media.library.profile
    )


def _has_und_in_inspection(inspection: dict) -> bool:
    """True when any audio/subtitle stream is undetermined (post-overrides)."""
    for stream in inspection.get("audio_streams", []):
        if (stream.get("language") or "und") == "und":
            return True
    for stream in inspection.get("subtitle_streams", []):
        if (stream.get("language") or "und") == "und":
            return True
    return False


def _sync_language_summary(media, inspection: dict, db: Session) -> None:
    """
    Refresh the row's language summary from a fresh inspection so the UI
    (und badge, stream lists) shows the same reality the enqueue gate uses.
    """
    def _langs(streams):
        out = []
        for s in streams:
            lang = s.get("language") or "und"
            if lang not in out:
                out.append(lang)
        return ", ".join(out) if out else None

    media.audio_languages = _langs(inspection.get("audio_streams", []))
    media.subtitle_languages = _langs(inspection.get("subtitle_streams", []))
    db.commit()


@app.post("/queue/{media_id}/enqueue")
def enqueue_media(media_id: int, request: Request, db: Session = Depends(get_db)):
    media = db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first()
    if not media or media.status != "pending":
        return RedirectResponse(url=request.headers.get("referer", "/"), status_code=303)

    # SAFETY: ONE fresh ffprobe decides both checks (und + profile
    # compliance). If the probe fails entirely we are conservative: the
    # file is treated as 'undetermined' and a human must decide.
    try:
        inspection = job_engine.inspect_file(media)
    except Exception:
        inspection = None

    # Keep the row summary honest: the UI shows the same per-stream
    # languages the gate below evaluates (a hidden 'und' must be visible
    # so the human can resolve it).
    if inspection is not None:
        _sync_language_summary(media, inspection, db)

    def _blocked_redirect(error: str) -> RedirectResponse:
        referer = request.headers.get("referer", "/")
        sep = "&" if "?" in referer else "?"
        return RedirectResponse(url=f"{referer}{sep}error={error}", status_code=303)

    if inspection is None:
        ui_logger.warning(
            "Enqueue blocked for media_file id=%s (%s): ffprobe failed (und)",
            media.id,
            media.file_name,
        )
        connect.fire_event(
            db,
            "UndBlocked",
            {
                "mediaId": media.id,
                "fileName": media.file_name,
                "library": media.library.name if media.library else "?",
                "reason": "probe_failed",
            },
        )
        return _blocked_redirect("und_blocked")

    if _has_und_in_inspection(inspection):
        ui_logger.warning(
            "Enqueue blocked for media_file id=%s (%s): unknown language (und)",
            media.id,
            media.file_name,
        )
        und_streams = [
            s.get("index")
            for s in inspection.get("audio_streams", []) + inspection.get("subtitle_streams", [])
            if (s.get("language") or "und") == "und"
        ]
        connect.fire_event(
            db,
            "UndBlocked",
            {
                "mediaId": media.id,
                "fileName": media.file_name,
                "library": media.library.name if media.library else "?",
                "reason": "und_streams",
                "undStreams": und_streams,
            },
        )
        return _blocked_redirect("und_blocked")

    if compliance.compliance_from_inspection(
        media, inspection, media.library.profile
    ):
        ui_logger.info(
            "Enqueue blocked for media_file id=%s (%s): profile already compliant",
            media.id,
            media.file_name,
        )
        return _blocked_redirect("profile_ok")

    media.status = "queued"
    db.commit()
    ui_logger.info("Enqueued media_file id=%s (%s)", media.id, media.file_name)

    return RedirectResponse(url=request.headers.get("referer", "/"), status_code=303)

@app.post("/queue/{media_id}/dequeue")
def dequeue_media(media_id: int, request: Request, db: Session = Depends(get_db)):
    media = db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first()
    if media and media.status == "queued":
        media.status = "pending"
        db.commit()
        ui_logger.info("Dequeued media_file id=%s (%s)", media.id, media.file_name)
    return RedirectResponse(url=request.headers.get("referer", "/"), status_code=303,)

@app.post("/queue/{media_id}/rescan")
def rescan_media(media_id: int, request: Request, db: Session = Depends(get_db)):
    media = (db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first())
    if media and media.status in ("completed", "failed"):
        # A completed file that already matches the profile is NOT
        # reprocessed (perfil OK). Failed files can always retry.
        if media.status == "completed" and _compliant_with_fresh_probe(media):
            ui_logger.info(
                "Rescan blocked for media_file id=%s (%s): profile already compliant",
                media.id,
                media.file_name,
            )
            referer = request.headers.get("referer", "/")
            sep = "&" if "?" in referer else "?"
            return RedirectResponse(
                url=f"{referer}{sep}error=profile_ok",
                status_code=303,
            )
        # Allow re-processing of completed files AND retry of failed files.
        # Failed files go back to 'pending' so the user can review (e.g.
        # last_error) before enqueueing again.
        media.status = "pending"
        media.started_at = None
        media.finished_at = None
        media.job_plan = None
        media.verification_result = None
        media.last_error = None
        media.warnings = None
        media.retry_count = 0
        media.next_retry_at = None
        db.commit()
        ui_logger.info("Rescanned media_file id=%s (%s) -> pending", media.id, media.file_name)

    return RedirectResponse(url=request.headers.get("referer", "/"), status_code=303,)

@app.post("/queue/{media_id}/refresh-metadata")
def refresh_media_metadata(media_id: int, request: Request, db: Session = Depends(get_db)):
    """Force a fresh ffprobe and refresh ONLY the summary card of a file.

    Does NOT touch status, the queue or any processing timestamp: it just
    brings the cached card back in sync with the file on disk and clears the
    "source changed" marker.
    """
    media = (db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first())
    if media and os.path.exists(media.full_path):
        try:
            st = os.stat(media.full_path)
            size, mtime = st.st_size, st.st_mtime
        except OSError as exc:
            size, mtime = None, None
            ui_logger.warning(
                "refresh-metadata: cannot stat %s: %s", media.full_path, exc
            )
        meta = get_video_metadata(media.full_path)
        if any(meta.get(f) is not None for f in SUMMARY_FIELDS):
            apply_fresh_metadata(media, meta, size, mtime)
            media.source_changed_at = None
            db.commit()
            ui_logger.info(
                "Refreshed metadata for media_file id=%s (%s)", media.id, media.file_name
            )
        else:
            ui_logger.warning(
                "refresh-metadata: ffprobe gave no usable metadata for media_file id=%s (%s)",
                media.id, media.file_name,
            )
    else:
        ui_logger.warning("refresh-metadata: file not found for media_file id=%s", media_id)

    return RedirectResponse(url=request.headers.get("referer", "/"), status_code=303,)

# --- WORKING WITH BATCH WORKS BY LIBRARIE ---

# --- COUNTING FILES ---
@app.get("/libraries/{library_id}/enqueue/preview")
def preview_enqueue_library(library_id: int, db: Session = Depends(get_db)):
    media_files = (
        db.query(models.MediaFile)
        .options(
            joinedload(models.MediaFile.library).joinedload(models.Library.profile)
        )
        .filter(
            models.MediaFile.library_id == library_id,
            models.MediaFile.status == "pending",
        )
        .all()
    )
    affected = sum(
        1
        for m in media_files
        if not compliance.compliance_from_summary(m, m.library.profile)
    )
    return {"affected_files": affected}

@app.get("/libraries/{library_id}/dequeue/preview")
def preview_dequeue_library(library_id: int, db: Session = Depends(get_db)):
    count = (
        db.query(func.count(models.MediaFile.id))
        .filter(
            models.MediaFile.library_id == library_id,
            models.MediaFile.status == "queued",
        )
        .scalar()
    )

    return {"affected_files": count}

@app.get("/libraries/{library_id}/rescan/preview")
def preview_rescan_library(library_id: int, db: Session = Depends(get_db)):
    media_files = (
        db.query(models.MediaFile)
        .options(
            joinedload(models.MediaFile.library).joinedload(models.Library.profile)
        )
        .filter(
            models.MediaFile.library_id == library_id,
            models.MediaFile.status.in_(("completed", "failed")),
        )
        .all()
    )
    affected = sum(
        1
        for m in media_files
        if not (
            m.status == "completed"
            and compliance.compliance_from_summary(m, m.library.profile)
        )
    )
    return {"affected_files": affected}

# --- BATCH UPDATES ---

@app.post("/libraries/{library_id}/enqueue")
def enqueue_library(
    library_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    media_files = (
        db.query(models.MediaFile)
        .options(
            joinedload(models.MediaFile.library).joinedload(models.Library.profile)
        )
        .filter(
            models.MediaFile.library_id == library_id,
            models.MediaFile.status == "pending",
        )
        .all()
    )

    enqueued = 0
    blocked = 0
    compliant = 0
    for media in media_files:
        # SAFETY: skip files with 'und' (human must decide).
        # Fresh probe only when the stored summary is missing (failed scan).
        needs_fresh = (
            media.audio_languages is None and media.subtitle_languages is None
        )
        if has_und_language(media, fresh=needs_fresh):
            blocked += 1
            continue

        # Skip files that already match the profile (perfil OK)
        if compliance.compliance_from_summary(media, media.library.profile):
            compliant += 1
            continue

        media.status = "queued"
        enqueued += 1

    db.commit()
    ui_logger.info(
        "Batch enqueue library id=%s: %s enqueued, %s compliant (skipped), %s blocked (und)",
        library_id,
        enqueued,
        compliant,
        blocked,
    )
    if blocked > 0:
        library_name = (
            media_files[0].library.name if media_files else f"library {library_id}"
        )
        connect.fire_event(
            db,
            "UndBlocked",
            {"library": library_name, "blockedCount": blocked, "reason": "batch"},
        )

    referer = request.headers.get("referer", "/")
    sep = "&" if "?" in referer else "?"
    batch_msg = quote(
        f"Enqueued: {enqueued} | Already compliant: {compliant} | "
        f"Blocked by unknown language (und): {blocked}"
    )
    return RedirectResponse(
        url=f"{referer}{sep}batch={batch_msg}",
        status_code=303,
    )

@app.post("/libraries/{library_id}/dequeue")
def dequeue_library(
    library_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    (
        db.query(models.MediaFile)
        .filter(
            models.MediaFile.library_id == library_id,
            models.MediaFile.status == "queued",
        )
        .update({models.MediaFile.status: "pending"}, synchronize_session=False)
    )
    db.commit()
    ui_logger.info("Batch dequeue library id=%s", library_id)

    return RedirectResponse(
        url=request.headers.get("referer", "/"),
        status_code=303,
    )

@app.post("/libraries/{library_id}/rescan")
def rescan_library(
    library_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    media_files = (
        db.query(models.MediaFile)
        .options(
            joinedload(models.MediaFile.library).joinedload(models.Library.profile)
        )
        .filter(
            models.MediaFile.library_id == library_id,
            models.MediaFile.status.in_(("completed", "failed")),
        )
        .all()
    )

    reset = 0
    skipped = 0
    for media in media_files:
        # Completed files that already match the profile stay as they are
        if (
            media.status == "completed"
            and compliance.compliance_from_summary(media, media.library.profile)
        ):
            skipped += 1
            continue

        media.status = "pending"
        media.started_at = None
        media.finished_at = None
        media.job_plan = None
        media.verification_result = None
        media.last_error = None
        media.warnings = None
        media.retry_count = 0
        media.next_retry_at = None
        reset += 1

    db.commit()
    ui_logger.info(
        "Batch rescan library id=%s: %s reset, %s skipped (compliant)",
        library_id,
        reset,
        skipped,
    )

    referer = request.headers.get("referer", "/")
    sep = "&" if "?" in referer else "?"
    batch_msg = quote(f"Rescanned: {reset} | Already compliant (skipped): {skipped}")
    return RedirectResponse(
        url=f"{referer}{sep}batch={batch_msg}",
        status_code=303,
    )

@app.post("/libraries/{library_id}/refresh-metadata")
def refresh_library_metadata(
    library_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Start a background metadata refresh for a whole library (fresh ffprobe).

    Metadata-only: status, queue and processing timestamps are untouched.
    Runs in a daemon thread (like the scan) so the request returns at once.
    """
    with _refresh_meta_lock:
        if library_id in _refresh_meta_inflight:
            ui_logger.info(
                "Refresh metadata skipped: library id=%s already in progress", library_id
            )
        else:
            _refresh_meta_inflight.add(library_id)

            def _run() -> None:
                work_db = SessionLocal()
                refreshed = 0
                skipped = 0
                try:
                    media_files = (
                        work_db.query(models.MediaFile)
                        .filter(models.MediaFile.library_id == library_id)
                        .all()
                    )
                    for media in media_files:
                        if not os.path.exists(media.full_path):
                            skipped += 1
                            continue
                        try:
                            st = os.stat(media.full_path)
                            size, mtime = st.st_size, st.st_mtime
                        except OSError:
                            size, mtime = None, None
                        meta = get_video_metadata(media.full_path)
                        if not any(meta.get(f) is not None for f in SUMMARY_FIELDS):
                            skipped += 1
                            ui_logger.warning(
                                "refresh-metadata: ffprobe gave no usable metadata for media_file id=%s (%s)",
                                media.id, media.file_name,
                            )
                            continue
                        apply_fresh_metadata(media, meta, size, mtime)
                        media.source_changed_at = None
                        refreshed += 1
                    work_db.commit()
                    ui_logger.info(
                        "Refreshed metadata for %s file(s) in library id=%s", refreshed, library_id
                    )
                except Exception:
                    ui_logger.exception("Refresh metadata crashed for library id=%s", library_id)
                finally:
                    work_db.close()
                    with _refresh_meta_lock:
                        _refresh_meta_inflight.discard(library_id)

            threading.Thread(
                target=_run, name=f"thresherr-refresh-meta-{library_id}", daemon=True
            ).start()
            ui_logger.info("Refresh metadata started in background for library id=%s", library_id)

    referer = request.headers.get("referer", "/")
    sep = "&" if "?" in referer else "?"
    batch_msg = quote("Refreshing metadata in background...")
    return RedirectResponse(
        url=f"{referer}{sep}batch={batch_msg}",
        status_code=303,
    )


# -------------------------------------------------
# GLOBAL SEARCH (topbar)
# -------------------------------------------------

@app.get("/api/search")
def global_search(
    q: str = "",
    limit: int = 10,
    db: Session = Depends(get_db),
):
    """Search media files by file name (title, quality, languages...)."""
    q = q.strip()
    if not q:
        return {"results": []}

    results = (
        db.query(models.MediaFile)
        .filter(models.MediaFile.file_name.ilike(f"%{q}%"))
        .order_by(models.MediaFile.id.desc())
        .limit(limit)
        .all()
    )
    return {
        "results": [
            {
                "id": m.id,
                "file_name": m.file_name,
                "library": m.library.name if m.library else "",
                "status": m.status,
            }
            for m in results
        ]
    }


# --- DASHBOARD POLLING API ---

def _set_display_languages(mf) -> None:
    """
    Apply stream overrides to the displayed language summary.

    A language assigned manually in the inspect modal replaces 'und' in the
    summary, and the overridden languages are exposed so the UI can paint
    them amber (visual hint: "edited by hand").
    """
    def split(raw):
        return [l.strip() for l in (raw or "").split(",") if l.strip()]

    mf.audio_override_langs = set()
    mf.subtitle_override_langs = set()
    audio_list = split(mf.audio_languages)
    sub_list = split(mf.subtitle_languages)

    if mf.stream_overrides:
        try:
            ovr = json.loads(mf.stream_overrides)
        except Exception:
            ovr = {}
        audio_ovr = [v for v in (ovr.get("audio") or {}).values() if v]
        sub_ovr = [v for v in (ovr.get("subtitle") or {}).values() if v]
        mf.audio_override_langs = set(audio_ovr)
        mf.subtitle_override_langs = set(sub_ovr)

        def apply(values, overrides):
            items = list(values)
            oi = 0
            for i, v in enumerate(items):
                if v == "und" and oi < len(overrides):
                    items[i] = overrides[oi]
                    oi += 1
            for extra in overrides[oi:]:
                if extra not in items:
                    items.append(extra)
            return items

        audio_list = apply(audio_list, audio_ovr)
        sub_list = apply(sub_list, sub_ovr)

    mf.audio_languages_list = audio_list or ["-"]
    mf.subtitle_languages_list = sub_list or ["-"]


@app.get("/api/media/status")
def get_media_status(
    status: str | None = Query(None),
    library: int | None = Query(None),
    q: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """
    Lightweight endpoint used by the dashboard polling logic.
    Returns the current (id, status) pairs, scoped to the active dashboard
    filters when given (all files when none are given), so filtered views
    poll fewer rows.
    """
    query = db.query(models.MediaFile.id, models.MediaFile.status)
    if status in ("pending", "queued", "processing", "completed", "failed"):
        query = query.filter(models.MediaFile.status == status)
    if library is not None:
        query = query.filter(models.MediaFile.library_id == library)
    if q:
        query = query.filter(models.MediaFile.file_name.ilike(f"%{q}%"))
    results = query.all()

    return [
        {"id": media_id, "status": media_status}
        for media_id, media_status in results
    ]

# --- DASHBOARD ROW DATA POLLING API ---

@app.get("/api/media/{media_id}/info")
def get_media_info(media_id: int, db: Session = Depends(get_db)):
    """Lightweight file card for the dashboard info modal (stored data only)."""
    media = (
        db.query(models.MediaFile)
        .options(
            joinedload(models.MediaFile.library).joinedload(models.Library.profile)
        )
        .filter(models.MediaFile.id == media_id)
        .first()
    )
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")
    compliant = (
        media.status in ("pending", "completed")
        and media.library is not None
        and media.library.profile is not None
        and compliance.compliance_from_summary(media, media.library.profile)
    )
    fmt_dt = _make_fmt_dt(db)
    saved = None
    if media.size_original is not None and media.size_final is not None:
        saved = media.size_original - media.size_final
    warnings = media.warnings
    if warnings is not None and not isinstance(warnings, str):
        warnings = str(warnings)
    metadata_spam = []
    if media.metadata_spam:
        try:
            parsed_spam = json.loads(media.metadata_spam)
            if isinstance(parsed_spam, list):
                metadata_spam = parsed_spam
        except (TypeError, ValueError):
            metadata_spam = []
    return {
        "id": media.id,
        "file_name": media.file_name,
        "full_path": media.full_path,
        "library": media.library.name if media.library else None,
        "profile": (
            media.library.profile.name
            if media.library is not None and media.library.profile is not None
            else None
        ),
        "subtitle_types_present": media.subtitle_types,
        "allowed_subtitle_types": (
            media.library.profile.subtitle_types
            if media.library is not None and media.library.profile is not None
            else None
        ),
        "status": media.status,
        "effective_status": "completed" if compliant else media.status,
        "profile_compliant": bool(compliant),
        "source_changed": media.source_changed_at is not None,
        "unreadable": media.unreadable_at is not None,
        "year": naming.extract_year(media.file_name),
        "resolution": media.resolution,
        "video_codec": _video_codec_label(media.video_codec) or None,
        "audio_codec": _audio_codec_label(media.audio_codec) or None,
        "audio_languages": media.audio_languages,
        "subtitle_codec": _sub_codec_label(media.subtitle_codec) or None,
        "subtitle_languages": media.subtitle_languages,
        "size_original": media.size_original,
        "size_final": media.size_final,
        "saved_bytes": saved,
        "created_at": fmt_dt(media.created_at) if media.created_at else None,
        "started_at": fmt_dt(media.started_at) if media.started_at else None,
        "finished_at": fmt_dt(media.finished_at) if media.finished_at else None,
        "last_error": media.last_error,
        "warnings": warnings,
        "metadata_spam": metadata_spam,
        "progress_pct": media.progress_pct if media.status == "processing" else None,
        "has_overrides": bool(media.stream_overrides),
    }


@app.get("/api/media/{media_id}/simulate")
def simulate_media(media_id: int, db: Session = Depends(get_db)):
    """Preview what the worker would do with this file (read-only: runs ffprobe
    and the plan builder, but never writes or processes anything)."""
    media = (
        db.query(models.MediaFile)
        .options(joinedload(models.MediaFile.library).joinedload(models.Library.profile))
        .filter(models.MediaFile.id == media_id)
        .first()
    )
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")
    if media.library is None or media.library.profile is None:
        raise HTTPException(status_code=400, detail="No library profile")
    try:
        inspection = job_engine.inspect_file(media)
        plan = job_engine.build_job_plan(media, media.library.profile, inspection)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"simulation failed: {exc}")

    audio_action = {s.get("index"): s.get("action") for s in plan.get("audio", {}).get("streams", [])}
    subs_action = {s.get("index"): s.get("action") for s in plan.get("subtitles", {}).get("streams", [])}
    cur_v = inspection.get("video") or {}
    cur_video = {
        "codec": cur_v.get("codec"),
        "codec_label": metadata_cleanup.video_codec_label(cur_v.get("codec")),
        "resolution": naming.quality_from_dimensions(cur_v.get("width"), cur_v.get("height")),
        "width": cur_v.get("width"),
        "height": cur_v.get("height"),
        "bitrate": cur_v.get("bitrate"),
        "action": (plan.get("video") or {}).get("action"),
    }
    cur_audio = [
        {"index": s.get("index"), "language": s.get("language"), "codec": s.get("codec"),
         "channels": s.get("channels"), "title": s.get("title"),
         "action": audio_action.get(s.get("index"))}
        for s in (inspection.get("audio_streams") or [])
    ]
    cur_subs = [
        {"index": s.get("index"), "language": s.get("language"), "codec": s.get("codec"),
         "sub_type": s.get("sub_type"), "title": s.get("title"),
         "action": subs_action.get(s.get("index"))}
        for s in (inspection.get("subtitle_streams") or [])
    ]

    plan_audio, removed_audio = [], []
    for s in plan.get("audio", {}).get("streams", []):
        action = s.get("action")
        if action == "remove":
            removed_audio.append({"index": s.get("index"), "language": s.get("language"),
                                  "codec": s.get("codec")})
            continue
        out_codec = s.get("target_codec") if action == "transcode" else s.get("codec")
        plan_audio.append({
            "index": s.get("index"), "language": s.get("language"), "action": action,
            "codec": out_codec, "channels": s.get("channels"),
            "set_default": bool(s.get("set_default")),
            "out_title": metadata_cleanup.audio_title(
                s.get("language"), out_codec, s.get("channels"), s.get("title")
            ),
        })

    plan_subs, removed_subs = [], []
    for s in plan.get("subtitles", {}).get("streams", []):
        action = s.get("action")
        if action == "remove":
            removed_subs.append({"index": s.get("index"), "language": s.get("language"),
                                 "codec": s.get("codec"), "sub_type": s.get("sub_type")})
            continue
        out_codec = s.get("mux_codec") or (
            s.get("target_codec") if action == "transcode" else s.get("codec")
        )
        plan_subs.append({
            "index": s.get("index"), "language": s.get("language"), "action": action,
            "codec": out_codec, "sub_type": s.get("sub_type"),
            "out_title": metadata_cleanup.subtitle_title(
                s.get("language"), bool(s.get("forced")), s.get("title"),
                bool(s.get("hearing_impaired")),
            ),
        })

    vplan = plan.get("video", {}) or {}
    vaction = vplan.get("action")
    vout_codec = vplan.get("target_codec_name") if vaction == "transcode" else vplan.get("codec")
    if vaction == "transcode" and vplan.get("scale_height"):
        vout_res = f"{vplan.get('scale_height')}p"
    else:
        vout_res = cur_video.get("resolution")

    spam_count = 0
    if media.metadata_spam:
        try:
            parsed_spam = json.loads(media.metadata_spam)
            if isinstance(parsed_spam, list):
                spam_count = len(parsed_spam)
        except (TypeError, ValueError):
            pass

    return {
        "profile": media.library.profile.name,
        "spam_count": spam_count,
        "current": {
            "container": inspection.get("container"),
            "video": cur_video,
            "audio": cur_audio,
            "subtitles": cur_subs,
        },
        "planned": {
            "container": plan.get("container"),
            "video": {
                "action": vaction,
                "codec": vout_codec,
                "codec_label": metadata_cleanup.video_codec_label(vout_codec),
                "resolution": vout_res,
            },
            "audio": plan_audio,
            "subtitles": plan_subs,
            "removed_audio": removed_audio,
            "removed_subtitles": removed_subs,
            "metadata_cleanup": True,
        },
    }


def _history_plan_summary(raw):
    if not raw:
        return None
    try:
        plan = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(plan, dict):
        return None

    def _counts(streams):
        keep = 0
        remove = 0
        for st in (streams or []):
            if st.get("action") in ("copy", "transcode"):
                keep += 1
            elif st.get("action") == "remove":
                remove += 1
        return keep, remove

    audio_keep, audio_remove = _counts((plan.get("audio") or {}).get("streams"))
    subs_keep, subs_remove = _counts((plan.get("subtitles") or {}).get("streams"))
    return {
        "container": plan.get("container"),
        "video_action": (plan.get("video") or {}).get("action"),
        "audio_kept": audio_keep,
        "audio_removed": audio_remove,
        "subtitles_kept": subs_keep,
        "subtitles_removed": subs_remove,
    }


def _history_entry(hid, file_name, status, started_at, finished_at,
                   verification, last_error, job_plan, size_original,
                   size_final, output_path, fmt_dt) -> dict:
    return {
        "id": hid,
        "file_name": file_name,
        "status": status,
        "started_at": fmt_dt(started_at) if started_at else None,
        "finished_at": fmt_dt(finished_at) if finished_at else None,
        "verification": verification,
        "error": last_error,
        "size_original": size_original,
        "size_final": size_final,
        "output_path": output_path,
        "summary": _history_plan_summary(job_plan),
    }


@app.get("/api/media/{media_id}/history")
def get_media_history(media_id: int, db: Session = Depends(get_db)):
    media = db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")
    fmt_dt = _make_fmt_dt(db)
    rows = (
        db.query(models.JobHistory)
        .filter(models.JobHistory.media_file_id == media_id)
        .order_by(models.JobHistory.id.desc())
        .all()
    )
    entries = [
        _history_entry(
            h.id, h.file_name, h.status, h.started_at, h.finished_at,
            h.verification_result, h.last_error, h.job_plan,
            h.size_original, h.size_final, h.output_path, fmt_dt,
        )
        for h in rows
    ]
    if not entries and (media.job_plan or media.status in ("completed", "failed")):
        # Files processed before the history table existed: one synthetic entry
        # built from the current row so the modal is never empty for them.
        entries.append(_history_entry(
            media.id, media.file_name, media.status, media.started_at,
            media.finished_at, media.verification_result, media.last_error,
            media.job_plan, media.size_original, media.size_final,
            media.full_path, fmt_dt,
        ))
    return entries


@app.get("/api/media/{media_id}/row")
def get_media_row(media_id: int, db: Session = Depends(get_db)):
    """
    Returns the full set of dashboard-visible fields for a single MediaFile.
    Used to refresh a table row when processing is completed.
    """
    media = (
        db.query(models.MediaFile)
        .filter(models.MediaFile.id == media_id)
        .first()
    )

    if not media:
        return {}

    # Fresh compliance for the refreshed row (a just-completed file that now
    # matches the profile must show the green check)
    compliant = (
        media.status in ("pending", "completed")
        and media.library is not None
        and media.library.profile is not None
        and compliance.compliance_from_summary(media, media.library.profile)
    )

    spam_list = []
    if media.metadata_spam:
        try:
            parsed_spam = json.loads(media.metadata_spam)
            if isinstance(parsed_spam, list):
                spam_list = parsed_spam
        except Exception:
            spam_list = []

    return {
        "id": media.id,
        "status": media.status,
        "effective_status": "completed" if compliant else media.status,
        "profile_compliant": compliant,
        "file_name": media.file_name,
        "year": naming.extract_year(media.file_name),

        "video_codec": naming.short_video_codec(media.video_codec),
        "resolution": media.resolution,

        "audio_codec": _audio_codec_label(media.audio_codec),
        "audio_languages": media.audio_languages,

        "subtitle_codec": media.subtitle_codec,
        "subtitle_languages": media.subtitle_languages,

        # Size formatted exactly like the dashboard (MB, rounded)
        "size_final_mb": (
            round(media.size_final / 1048576)
            if media.size_final is not None
            else None
        ),
        "size_original_mb": (
            round(media.size_original / 1048576)
            if media.size_original is not None
            else None
        ),

        # Stale-card marker: the file behind this row was replaced on disk.
        "source_changed": media.source_changed_at is not None,
        "source_changed_at": (
            media.source_changed_at.isoformat()
            if media.source_changed_at is not None
            else None
        ),

        # Metadata spam marker: update the ⚠ spam badge in every view.
        "has_spam": bool(spam_list),
        "metadata_spam": spam_list,

        # Unreadable marker: the file could not be read at all.
        "unreadable": media.unreadable_at is not None,
    }

# --- DASHBOARD STATS POLLING API ---

@app.get("/api/dashboard/stats")
def get_dashboard_stats(db: Session = Depends(get_db)):
    """
    Lightweight endpoint used by the dashboard polling logic.
    Returns global storage statistics as JSON.
    """
    return compute_global_stats(db)


@app.get("/api/queue/progress")
def get_queue_progress(db: Session = Depends(get_db)):
    """
    Live encode progress for files currently in 'processing'.

    Polled by the dashboard and the queue UI (~2s) to draw the progress bars:
    percentage, ETA (seconds), ffmpeg speed (x realtime) and current fps.
    """
    rows = (
        db.query(models.MediaFile)
        .filter(models.MediaFile.status == "processing")
        .all()
    )
    return [
        {
            "id": mf.id,
            "pct": mf.progress_pct,
            "eta_s": mf.progress_eta_s,
            "speed": mf.progress_speed,
            "fps": mf.progress_fps,
        }
        for mf in rows
    ]
    
# ---------------------------------------------------------
# FILE SYSTEM BROWSING (DOCKER CONTAINER ONLY)
# ---------------------------------------------------------

ALLOWED_BASE_PATHS = {
    "media": "/media",
    "temp": "/temp",
}


def list_directories(base_key: str, path: str | None = None):
    """
    Safely list directories inside allowed base paths.
    This function never allows escaping the allowed base directory.
    """

    base_path = ALLOWED_BASE_PATHS[base_key]
    current_path = path or base_path

    real_base_path = os.path.realpath(base_path)
    real_current_path = os.path.realpath(current_path)

    # Security check: never allow escaping the base directory.
    # (startswith WITHOUT a separator would accept /media_evil as /media)
    if real_current_path != real_base_path and not real_current_path.startswith(
        real_base_path + os.sep
    ):
        raise HTTPException(status_code=403, detail="Access denied")

    if not os.path.isdir(real_current_path):
        raise HTTPException(status_code=404, detail="Directory not found")

    directories = []

    try:
        for entry in os.listdir(real_current_path):
            full_path = os.path.join(real_current_path, entry)
            if os.path.isdir(full_path):
                directories.append({
                    "name": entry,
                    "path": full_path,
                })
    except Exception:
        raise HTTPException(status_code=500, detail="Unable to read directory")

    return {
        "current_path": real_current_path,
        "directories": directories,
    }


@app.get("/api/browse/media")
def browse_media(path: str | None = Query(default=None)):
    """
    Browse directories inside /media
    """
    return list_directories("media", path)


@app.get("/api/browse/temp")
def browse_temp(path: str | None = Query(default=None)):
    """
    Browse directories inside /temp
    """
    return list_directories("temp", path)

# -------------------------------------------------
# FFPROBE RAW METADATA (UI / MANUAL INSPECTION)
# -------------------------------------------------

@app.get("/api/media/{media_id}/ffprobe")
def get_media_ffprobe(media_id: int, db: Session = Depends(get_db)):
    """
    Returns full ffprobe JSON output for a media file.
    Used for manual stream inspection and overrides.
    """

    media = (
        db.query(models.MediaFile)
        .filter(models.MediaFile.id == media_id)
        .first()
    )

    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")

    if not os.path.exists(media.full_path):
        raise HTTPException(status_code=404, detail="Media file not found on disk")

    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
        media.full_path,
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=20,
        )

        return json.loads(result.stdout)

    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"ffprobe failed: {exc}",
        )

# -------------------------------------------------
# AUTO-DETECT LANGUAGE (Whisper on demand, inspect modal)
# -------------------------------------------------

WHISPER_DEFAULT_URL = "http://whisper:8000/v1"

# Triple-sampling defaults: 45 s clips at 20/50/80% of the stream, with an
# early stop when the first two samples agree. Files under ~10 minutes get a
# single 45 s sample at 20%. See _detect_audio_language_whisper.
WHISPER_SAMPLE_SECONDS = 45
WHISPER_SAMPLE_FRACTIONS = (0.2, 0.5, 0.8)
WHISPER_MULTI_SAMPLE_MIN_SECONDS = 600.0
WHISPER_SEEK_RETRY_SECONDS = 10.0
# Minimum mean avg_logprob gap (forced decodes) to call a tie-break winner.
WHISPER_TIEBREAK_MIN_MARGIN = 0.05


def _probe_audio_duration(file_path: str) -> float | None:
    """Best-effort media duration (seconds), for sample placement."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", file_path],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return float(json.loads(result.stdout)["format"]["duration"])
    except Exception:
        return None


def _extract_audio_sample(file_path: str, stream_index: int, offset: float, out: str,
                          seconds: int = WHISPER_SAMPLE_SECONDS) -> bool:
    """Extract up to `seconds` of mono 16k mp3 from the stream at offset. True if usable."""
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-ss", str(offset),
            "-i", file_path, "-map", f"0:{stream_index}", "-t", str(seconds), "-vn",
            "-ac", "1", "-ar", "16000", "-f", "mp3", out,
        ],
        capture_output=True,
        text=True,
        timeout=90,
    )
    return result.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0


def _whisper_transcribe(sample: str, base_url: str, language: str | None = None) -> dict | None:
    """POST the sample to the local Whisper service (verbose_json).

    `language` optionally forces the Whisper language code (ISO 639-1, e.g.
    "es") — used by the tie-break to compare candidate decodes.
    """
    try:
        boundary = "----thresherr" + secrets.token_hex(8)
        with open(sample, "rb") as fh:
            audio = fh.read()
        lang_field = ""
        if language:
            lang_field = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="language"\r\n\r\n'
                f"{language}\r\n"
            )
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="sample.mp3"\r\n'
            f"Content-Type: audio/mpeg\r\n\r\n"
        ).encode() + audio + (
            f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="model"\r\n\r\n'
            f"Systran/faster-whisper-small\r\n"
        ).encode() + lang_field.encode() + (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="response_format"\r\n\r\n'
            f"verbose_json\r\n"
            f"--{boundary}--\r\n"
        ).encode()

        req = urllib.request.Request(
            base_url.rstrip("/") + "/audio/transcriptions",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        ui_logger.warning("Whisper transcription failed: %s", exc)
        return None


def _whisper_sample_vote(file_path: str, stream_index: int, base_url: str, offset: float,
                         sample: str) -> tuple[str, str | None, str | None]:
    """Extract a 45s clip at `offset` and ask Whisper for its language.

    Returns (status, lang, raw_lang): status is "vote" (speech found, lang is
    the normalized code, raw_lang the Whisper ISO 639-1 code), "empty" (no
    audible speech — Whisper would only return its language prior), "broken"
    (extraction failed twice — damaged seek point) or "error" (Whisper request
    failed). Anything but "vote" discards the sample.
    """
    def extract(at: float) -> bool:
        return _extract_audio_sample(file_path, stream_index, at, sample)

    # Damaged files: retry 10s before the failing seek point, then no vote.
    if not extract(offset) and not extract(max(0.0, offset - WHISPER_SEEK_RETRY_SECONDS)):
        return "broken", None, None
    data = _whisper_transcribe(sample, base_url)
    if not data:
        return "error", None, None
    text = (data.get("text") or "").strip()
    if not text:
        return "empty", None, None
    raw_lang = data.get("language")
    return "vote", language_detect._normalize_lang(raw_lang), raw_lang


def _whisper_sample_label(fraction: float, duration: float | None) -> str:
    """'@20%' when the duration is known, '@start' when it could not be probed."""
    if duration:
        return f"@{int(round(fraction * 100))}%"
    return "@start"


def _whisper_avg_logprob(data: dict | None) -> float | None:
    """Duration-weighted mean of segment avg_logprob; None when no segments."""
    if not data:
        return None
    segs = data.get("segments") or []
    total = 0.0
    acc = 0.0
    for seg in segs:
        span = (seg.get("end") or 0.0) - (seg.get("start") or 0.0)
        lp = seg.get("avg_logprob")
        if span > 0 and lp is not None:
            total += span
            acc += lp * span
    if total <= 0:
        return None
    return acc / total


def _whisper_adjudicate(file_path: str, stream_index: int, base_url: str, duration: float,
                        valid_samples: list, sample: str) -> tuple[str | None, float | None]:
    """Tie-break between two candidate languages using forced decodes.

    Re-extracts every valid sample and transcribes it once per candidate with
    that candidate forced (Whisper `language` hint). The language that decodes
    the samples best (higher mean avg_logprob) wins, provided the margin is at
    least WHISPER_TIEBREAK_MIN_MARGIN; otherwise the tie stands (und). Returns
    (winner_lang, margin) or (None, margin).

    `valid_samples` entries are (fraction, normalized_lang, raw_whisper_lang).
    """
    candidates: list[str] = []
    raw_for: dict[str, str] = {}
    for _fraction, lang, raw in valid_samples:
        if lang and lang not in candidates:
            candidates.append(lang)
        if lang and raw:
            raw_for.setdefault(lang, raw)
    if len(candidates) != 2:
        return None, None

    scores: dict[str, list[float]] = {cand: [] for cand in candidates}
    for cand in candidates:
        for fraction, _lang, _raw in valid_samples:
            offset = fraction * duration
            if not _extract_audio_sample(file_path, stream_index, offset, sample):
                continue
            data = _whisper_transcribe(sample, base_url, language=raw_for[cand])
            lp = _whisper_avg_logprob(data)
            if lp is not None:
                scores[cand].append(lp)

    def mean_of(cand: str) -> float:
        return sum(scores[cand]) / len(scores[cand]) if scores[cand] else -99.0

    best = max(candidates, key=mean_of)
    second = min(candidates, key=mean_of)
    margin = mean_of(best) - mean_of(second)
    if best == second or margin < WHISPER_TIEBREAK_MIN_MARGIN:
        return None, margin
    return best, margin


def _detect_audio_language_whisper(file_path: str, stream_index: int, base_url: str) -> dict | None:
    """
    Triple sampling (45 s at 20/50/80%) with the local Whisper service.

    Rules:
      - A sample only votes when Whisper actually transcribed speech; empty
        transcripts (studio logos, music-only passages, damaged audio) would
        just return the model prior (usually 'en'), so they are discarded.
      - If the 20% and 50% samples both vote for the same language, the 80%
        sample is skipped (early stop).
      - Majority of the valid votes wins. A 1-1 tie (two candidate languages)
        is adjudicated by forcing each candidate on every valid sample and
        keeping the language that decodes best (avg_logprob); if the margin is
        too small the stream stays 'und' for the human to decide.
      - Files under ~10 minutes get a single 45 s sample at 20% (start when
        the duration can't be probed).

    Returns a dict {language, winner_votes, valid, samples, tiebreak, margin}
    where `samples` holds per-sample tokens (e.g. 'spa@20% · [skip@80%]'), or
    None when Whisper is not configured.
    """
    if not base_url:
        return None
    sample = f"/tmp/thresherr_lang_{os.getpid()}_{stream_index}.mp3"
    try:
        duration = _probe_audio_duration(file_path)
        if duration and duration > WHISPER_MULTI_SAMPLE_MIN_SECONDS:
            fractions = list(WHISPER_SAMPLE_FRACTIONS)
        else:
            fractions = [WHISPER_SAMPLE_FRACTIONS[0]]

        results: list[tuple[str, str | None]] = []
        tokens: list[str] = []
        votes: dict[str, int] = {}
        valid_samples: list[tuple[float, str, str]] = []  # (fraction, lang, raw_lang)
        valid = 0

        for pos, fraction in enumerate(fractions):
            # Early stop: first two samples both voted and agree -> skip 80%.
            if pos == 2 and len(results) == 2:
                st0, lang0 = results[0]
                st1, lang1 = results[1]
                if st0 == "vote" and st1 == "vote" and lang0 == lang1:
                    tokens.append(f"[skip{_whisper_sample_label(fraction, duration)}]")
                    break

            offset = fraction * duration if duration else 0.0
            status, lang, raw_lang = _whisper_sample_vote(file_path, stream_index, base_url, offset, sample)
            results.append((status, lang))
            label = _whisper_sample_label(fraction, duration)
            if status == "vote" and lang:
                votes[lang] = votes.get(lang, 0) + 1
                valid += 1
                valid_samples.append((fraction, lang, raw_lang or lang))
                tokens.append(f"{lang}{label}")
            else:
                reason = {"empty": "no-speech", "broken": "broken", "error": "error"}.get(status, status)
                tokens.append(f"[{reason}{label}]")

        winner = None
        if votes:
            ranked = sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))
            if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
                winner = ranked[0][0]

        tiebreak = False
        margin: float | None = None
        if not winner and valid >= 2 and duration:
            # No majority: adjudicate between the two candidate languages by
            # forced decodes (the true language decodes the samples best).
            winner, margin = _whisper_adjudicate(
                file_path, stream_index, base_url, duration, valid_samples, sample
            )
            if winner:
                tiebreak = True
        return {
            "language": winner,
            "winner_votes": votes.get(winner, 0) if winner else 0,
            "valid": valid,
            "samples": tokens,
            "tiebreak": tiebreak,
            "margin": margin,
        }
    finally:
        try:
            if os.path.exists(sample):
                os.remove(sample)
        except OSError:
            pass


@app.post("/api/media/{media_id}/auto-detect-language")
def auto_detect_language(media_id: int, db: Session = Depends(get_db)):
    """
    On-demand cascade for a single file (inspect modal button):
    Whisper for und audio streams, fastText for und text subtitles.
    Detected languages are saved as stream overrides (the worker applies
    them and tags the output).
    """
    media = db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")

    try:
        inspection = job_engine.inspect_file(media)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"ffprobe failed: {exc}")

    base_url = _get_setting(db, "whisper_base_url", WHISPER_DEFAULT_URL) or ""
    detected_audio = {}
    detected_sub = {}
    summary_parts: list[str] = []

    for stream in inspection.get("audio_streams", []):
        if (stream.get("language") or "und") != "und":
            continue
        det = _detect_audio_language_whisper(media.full_path, stream["index"], base_url)
        if det is None:
            continue  # Whisper not configured
        idx = stream["index"]
        line = " · ".join(det["samples"])
        if det["language"]:
            detected_audio[str(idx)] = det["language"]
            if det.get("tiebreak"):
                margin = det.get("margin") or 0.0
                verdict = f"{det['language']} (tiebreak Δ{margin:.2f})"
            else:
                verdict = f"{det['language']} {det['winner_votes']}/{det['valid']}"
        elif det["valid"] > 0:
            verdict = "und (tie)"
        else:
            verdict = "no usable speech"
        summary_parts.append(f"audio #{idx}: {line} → {verdict}")
        ui_logger.info(
            "Whisper langdetect media id=%s stream #%s: %s → %s",
            media_id, idx, line, verdict,
        )

    # First und TEXT subtitle (image subs have no text for fastText)
    for stream in inspection.get("subtitle_streams", []):
        if (stream.get("language") or "und") != "und":
            continue
        if stream.get("codec") not in ("subrip", "ass", "vtt", "srt"):
            continue
        det = language_detect.detect_subtitle_language_fasttext(media.full_path)
        if det:
            detected_sub[str(stream["index"])] = det[0]["language"]
            summary_parts.append(f"subtitle: {det[0]['language']} (fastText)")
        break

    saved = bool(detected_audio or detected_sub)
    summary = " | ".join(summary_parts) if summary_parts else None
    if not saved:
        return {"detected": {"audio": {}, "subtitle": {}}, "saved": False, "summary": summary}

    overrides = {}
    if media.stream_overrides:
        try:
            overrides = json.loads(media.stream_overrides)
        except Exception:
            overrides = {}
    overrides.setdefault("audio", {}).update(detected_audio)
    overrides.setdefault("subtitle", {}).update(detected_sub)
    media.stream_overrides = json.dumps(overrides)
    db.commit()
    ui_logger.info(
        "Auto-detected languages for media_file id=%s: audio=%s subtitle=%s",
        media_id,
        detected_audio,
        detected_sub,
    )
    return {"detected": {"audio": detected_audio, "subtitle": detected_sub}, "saved": True, "summary": summary}


# -------------------------------------------------
# STREAM LANGUAGE OVERRIDES (UI / MANUAL EDITING)
# -------------------------------------------------
@app.get("/api/media/{media_id}/stream-overrides")
def get_stream_overrides(media_id: int, db: Session = Depends(get_db)):
    """
    Returns saved per-stream language overrides for a media file.
    """
    media = (
        db.query(models.MediaFile)
        .filter(models.MediaFile.id == media_id)
        .first()
    )

    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")

    if not media.stream_overrides:
        return {}

    try:
        return json.loads(media.stream_overrides)
    except Exception:
        # If data is corrupted, do not crash the UI
        return {}

@app.post("/api/media/{media_id}/stream-overrides")
def save_stream_overrides(
    media_id: int,
    payload: Optional[Dict] = Body(None),
    db: Session = Depends(get_db),
):
    """
    Saves per-stream language overrides as JSON string in the database.
    Expected payload format:
    {
      "audio": { "1": "spa", "2": "eng" },
      "subtitle": { "5": "spa" }
    }
    """
    media = db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    # Clear = NULL
    if payload is None:
        media.stream_overrides = None
    else:
        media.stream_overrides = json.dumps(payload)

    db.commit()
    ui_logger.debug("Stream overrides saved for media_file id=%s", media_id)
    return {"ok": True}

def _contains_und(value: str | None) -> bool:
    """
    Returns True if a comma-separated language summary contains 'und'.
    """
    if not value:
        return False
    return any(lang.strip() == "und" for lang in value.split(","))


def has_und_language(media: models.MediaFile, fresh: bool = False) -> bool:
    """
    Returns True if there is any 'und' language in audio or subtitles,
    taking stream_overrides into account.

    fresh=True performs a real ffprobe call instead of relying on the
    summary fields stored at scan time (which may be stale or missing).
    If ffprobe fails entirely we are conservative: the file is considered
    'undetermined' and a human must decide.
    """

    # 1. If overrides exist, they have priority
    if media.stream_overrides:
        try:
            overrides = json.loads(media.stream_overrides)

            for lang in overrides.get("audio", {}).values():
                if lang == "und":
                    return True

            for lang in overrides.get("subtitle", {}).values():
                if lang == "und":
                    return True

            # Overrides exist and none is 'und'
            return False

        except Exception:
            # If overrides are broken, be conservative
            return True

    # 2. Source of truth: fresh ffprobe (individual enqueue) or stored summary (batch)
    if fresh:
        meta = get_video_metadata(media.full_path)

        # ffprobe failed entirely (no video info either) -> cannot determine
        # -> human must decide
        if (
            meta.get("video_codec") is None
            and meta.get("audio_languages") is None
            and meta.get("subtitle_languages") is None
        ):
            return True

        return _contains_und(meta.get("audio_languages")) or _contains_und(
            meta.get("subtitle_languages")
        )

    return _contains_und(media.audio_languages) or _contains_und(
        media.subtitle_languages
    )


# -------------------------------------------------
# SYSTEM: LOGS (*arr-style, System -> Logs)
# -------------------------------------------------

LOGS_PER_PAGE = 50


def _madrid_day_bounds(date_str: str) -> tuple[datetime, datetime] | None:
    """
    'YYYY-MM-DD' in Europe/Madrid -> (start_utc_naive, end_utc_naive_exclusive).
    Returns None when the string is invalid or the zone database is
    unavailable (the filter is then ignored, never crashes).
    """
    try:
        from datetime import timezone as _dt_timezone
        from zoneinfo import ZoneInfo

        day = datetime.strptime(date_str, "%Y-%m-%d")
        tz = ZoneInfo("Europe/Madrid")
        start = day.replace(tzinfo=tz).astimezone(_dt_timezone.utc).replace(tzinfo=None)
        end = (
            (day + timedelta(days=1))
            .replace(tzinfo=tz)
            .astimezone(_dt_timezone.utc)
            .replace(tzinfo=None)
        )
        return start, end
    except Exception:
        return None


@app.get("/system/logs", response_class=HTMLResponse)
def system_logs(
    request: Request,
    level: str = "all",
    q: str = "",
    from_date: str = "",
    to_date: str = "",
    page: int = 1,
    db: Session = Depends(get_db),
):
    """System -> Logs: paginated table with level filter, text search and
    date range (from_date/to_date, interpreted in Europe/Madrid)."""
    # Normalize: only keep parseable dates so echoed inputs stay clean.
    from_ok = _madrid_day_bounds(from_date) is not None
    to_ok = _madrid_day_bounds(to_date) is not None
    from_date = from_date if from_ok else ""
    to_date = to_date if to_ok else ""

    query = db.query(models.Log)
    if level != "all":
        if level == "error":
            query = query.filter(models.Log.level.in_(("ERROR", "FATAL")))
        else:
            query = query.filter(models.Log.level == level.upper())
    if q:
        query = query.filter(models.Log.message.ilike(f"%{q}%"))
    if from_date:
        start, _end = _madrid_day_bounds(from_date)
        query = query.filter(models.Log.time >= start)
    if to_date:
        _start, end = _madrid_day_bounds(to_date)
        query = query.filter(models.Log.time < end)

    total = query.count()
    logs = (
        query.order_by(models.Log.id.desc())
        .offset((page - 1) * LOGS_PER_PAGE)
        .limit(LOGS_PER_PAGE)
        .all()
    )
    has_more = (page * LOGS_PER_PAGE) < total

    # HTMX "load more" requests get only the rows fragment
    is_hx = request.headers.get("HX-Request") == "true"
    template_name = "_log_rows.html" if is_hx else "system_logs.html"

    return render(
        request=request,
        name=template_name,
        db=db,
        logs=logs,
        level=level,
        q=q,
        from_date=from_date,
        to_date=to_date,
        page=page,
        has_more=has_more,
    )


# -------------------------------------------------
# SYSTEM: LOG FILES (*arr-style, System -> Log Files)
# -------------------------------------------------

_LOG_FILE_RE = re.compile(r"^thresherr(\.debug|\.trace)?\.txt(\.\d+)?$")
_VIEW_TAIL_BYTES = 256 * 1024


def _safe_log_file_name(file_name: str) -> str:
    """Validate a log file name; never allow paths or arbitrary files."""
    if not _LOG_FILE_RE.fullmatch(file_name or ""):
        raise HTTPException(status_code=400, detail="Invalid log file name")
    return file_name


def _list_log_files() -> list[dict]:
    files = []
    for path in glob.glob(os.path.join(LOG_DIR, "thresherr*.txt*")):
        st = os.stat(path)
        files.append(
            {
                "name": os.path.basename(path),
                "size": st.st_size,
                "mtime": st.st_mtime,
            }
        )
    files.sort(key=lambda f: f["name"])
    return files


def _read_tail(path: str, max_bytes: int) -> str:
    """Read the last max_bytes of a file (log files can be huge)."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size <= max_bytes:
            data = f.read()
        else:
            f.seek(size - max_bytes)
            data = f.read()
    return data.decode("utf-8", errors="replace")


@app.get("/system/logfiles", response_class=HTMLResponse)
def system_logfiles(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    fmt_dt = _make_fmt_dt(db)
    files = [
        {**f, "mtime_str": fmt_dt(datetime.fromtimestamp(f["mtime"]))}
        for f in _list_log_files()
    ]
    return render(
        request=request,
        name="system_logfiles.html",
        db=db,
        **stats,
        files=files,
        log_dir=LOG_DIR,
    )


@app.get("/system/logfiles/view/{file_name}", response_class=HTMLResponse)
def view_log_file(file_name: str, request: Request, db: Session = Depends(get_db)):
    name = _safe_log_file_name(file_name)
    path = os.path.join(LOG_DIR, name)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Log file not found")

    stats = compute_global_stats(db)
    return render(
        request=request,
        name="system_logview.html",
        db=db,
        **stats,
        file_name=name,
        content=_read_tail(path, _VIEW_TAIL_BYTES),
        truncated=os.path.getsize(path) > _VIEW_TAIL_BYTES,
    )


@app.get("/system/logfiles/download/{file_name}")
def download_log_file(file_name: str):
    name = _safe_log_file_name(file_name)
    path = os.path.join(LOG_DIR, name)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Log file not found")
    return FileResponse(path, media_type="text/plain", filename=name)


@app.post("/system/logfiles/delete/{file_name}")
def delete_log_file(file_name: str):
    name = _safe_log_file_name(file_name)
    path = os.path.join(LOG_DIR, name)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Log file not found")
    os.remove(path)
    ui_logger.info("Log file deleted: %s", name)
    return RedirectResponse(url="/system/logfiles", status_code=303)


# -------------------------------------------------
# SYSTEM: STATUS & HEALTH (*arr-style, System -> Status)
# -------------------------------------------------
# General info (versions/uptime/DB/worker) + storage usage + health checks.
# Health checks report PROBLEMS only; an empty list means everything is fine
# (same philosophy as Radarr/Sonarr System -> Status).

@app.get("/system/status", response_class=HTMLResponse)
def system_status(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    fmt_dt = _make_fmt_dt(db)
    ws = health.worker_state(db)
    uptime_seconds = (
        datetime.now(timezone.utc).replace(tzinfo=None) - APP_START_TIME
    ).total_seconds()
    return render(
        request=request,
        name="system_status.html",
        db=db,
        **stats,
        app_version=APP_VERSION,
        python_version=health.python_version(),
        sqlite_version=health.sqlite_version(),
        db_info=health.db_info(DB_PATH),
        uptime=health.format_duration(uptime_seconds),
        worker=ws,
        worker_last_seen=fmt_dt(ws["last_seen"]) if ws["last_seen"] else None,
        worker_started=fmt_dt(ws["started_at"]) if ws["started_at"] else None,
        storage=health.storage_info(),
        health_issues=health.run_health_checks(db, DB_PATH),
        fmt_bytes=health.format_bytes,
    )


# -------------------------------------------------
# SYSTEM: TASKS (*arr-style, System -> Tasks)
# -------------------------------------------------
# Scheduled tasks: Scan Libraries (interval configurable), Recycle Bin
# Cleanup and Backups. The worker runs them in its ~hourly housekeeping
# block; the Execute buttons (and the API) run them immediately. Every run
# records its outcome in the settings table for the Tasks page.

@app.get("/system/tasks", response_class=HTMLResponse)
def system_tasks(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    fmt_dt = _make_fmt_dt(db)
    return render(
        request=request,
        name="system_tasks.html",
        db=db,
        **stats,
        scan_state=tasks.scan_state(db),
        recycle_state=tasks.recycle_state(db),
        backup_state=tasks.backup_state(db),
        worker=health.worker_state(db),
        fmt_dt=fmt_dt,
    )


@app.get("/system/workers", response_class=HTMLResponse)
def system_workers(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    fmt_dt = _make_fmt_dt(db)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stale_seconds = getattr(health, "WORKER_STALE_SECONDS", 90)
    rows = []
    active_by_worker = {}
    try:
        for job in db.query(models.Job).filter(models.Job.status.in_(("leased", "running"))).all():
            active_by_worker[job.worker_id] = job
    except Exception:
        pass
    for w in db.query(models.Worker).order_by(models.Worker.id.asc()).all():
        age = (now - w.last_seen).total_seconds() if w.last_seen else None
        online = age is not None and age <= stale_seconds
        caps = {}
        if w.capabilities:
            try:
                caps = json.loads(w.capabilities) or {}
            except Exception:
                caps = {}
        accel = caps.get("accel") if isinstance(caps, dict) else {}
        metrics = {}
        if w.metrics:
            try:
                metrics = json.loads(w.metrics) or {}
            except Exception:
                metrics = {}
        job = active_by_worker.get(w.id)
        media = None
        if job is not None:
            media = db.query(models.MediaFile).filter(models.MediaFile.id == job.media_file_id).first()
        rows.append({
            "id": w.id,
            "name": w.name,
            "worker_key": w.worker_key,
            "status": w.status,
            "enabled": bool(w.enabled),
            "version": w.version,
            "created_at": fmt_dt(w.created_at) if w.created_at else None,
            "path_mappings": (
                caps.get("path_mappings")
                if isinstance(caps, dict) and isinstance(caps.get("path_mappings"), dict)
                else {}
            ),
            "online": bool(online),
            "last_seen": fmt_dt(w.last_seen) if w.last_seen else None,
            "age_seconds": int(age) if age is not None else None,
            "accel_requested": accel.get("requested") if isinstance(accel, dict) else None,
            "accel": accel.get("effective") if isinstance(accel, dict) else None,
            "metrics": metrics if isinstance(metrics, dict) else {},
            "job_id": job.id if job else None,
            "job_status": job.status if job else None,
            "media_name": media.file_name if media else None,
            "media_id": media.id if media else None,
            "progress_pct": media.progress_pct if media else None,
        })
    return render(
        request=request,
        name="system_workers.html",
        db=db,
        **stats,
        workers=rows,
        worker=health.worker_state(db),
        error=request.query_params.get("error"),
    )


@app.get("/system/jobs", response_class=HTMLResponse)
def system_jobs(
    request: Request,
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    stats = compute_global_stats(db)
    fmt_dt = _make_fmt_dt(db)
    valid = {"queued", "leased", "running", "completed", "failed", "expired", "cancelled"}
    status_filter = (status or "").strip().lower() or None
    if status_filter not in valid:
        status_filter = None
    counts_rows = (
        db.query(models.Job.status, func.count(models.Job.id))
        .group_by(models.Job.status)
        .all()
    )
    counts = {str(k): int(v) for k, v in counts_rows}
    q = db.query(models.Job).order_by(models.Job.id.desc())
    if status_filter:
        q = q.filter(models.Job.status == status_filter)
    jobs = q.limit(300).all()
    media_ids = {j.media_file_id for j in jobs}
    worker_ids = {j.worker_id for j in jobs if j.worker_id is not None}
    media_map = (
        {m.id: m for m in db.query(models.MediaFile).filter(models.MediaFile.id.in_(media_ids)).all()}
        if media_ids else {}
    )
    worker_map = (
        {w.id: w for w in db.query(models.Worker).filter(models.Worker.id.in_(worker_ids)).all()}
        if worker_ids else {}
    )
    rows = []
    for j in jobs:
        m = media_map.get(j.media_file_id)
        w = worker_map.get(j.worker_id)
        rows.append({
            "id": j.id,
            "media_id": j.media_file_id,
            "media_name": m.file_name if m else None,
            "media_status": m.status if m else None,
            "progress_pct": m.progress_pct if m else None,
            "worker_id": j.worker_id,
            "worker_name": w.name if w else None,
            "status": j.status,
            "attempt": j.attempt,
            "created_at": fmt_dt(j.created_at) if j.created_at else None,
            "started_at": fmt_dt(j.started_at) if j.started_at else None,
            "finished_at": fmt_dt(j.finished_at) if j.finished_at else None,
            "lease_expires_at": fmt_dt(j.lease_expires_at) if j.lease_expires_at else None,
            "error": j.error,
        })
    return render(
        request=request,
        name="system_jobs.html",
        db=db,
        **stats,
        jobs=rows,
        counts=counts,
        status_filter=status_filter or "all",
        total_jobs=sum(counts.values()),
    )


@app.post("/system/workers/{worker_id}/delete")
def system_worker_delete(worker_id: int, db: Session = Depends(get_db)):
    worker = db.query(models.Worker).filter(models.Worker.id == worker_id).first()
    if worker:
        active = (
            db.query(models.Job)
            .filter(models.Job.worker_id == worker_id, models.Job.status.in_(("leased", "running")))
            .first()
        )
        if active:
            return RedirectResponse(url="/system/workers?error=busy", status_code=303)
        db.query(models.Job).filter(models.Job.worker_id == worker_id).update(
            {models.Job.worker_id: None}, synchronize_session=False
        )
        db.delete(worker)
        db.commit()
        ui_logger.info("Worker removed via UI: id=%s", worker_id)
    return RedirectResponse(url="/system/workers", status_code=303)


@app.post("/system/tasks/scan/execute")
def execute_scan_task():
    started = _start_scan_background()
    msg = "Scan started in background" if started else "Scan already running"
    return RedirectResponse(
        url=f"/system/tasks?batch={quote(msg)}", status_code=303
    )


@app.post("/system/tasks/recycle/execute")
def execute_recycle_task(db: Session = Depends(get_db)):
    out = tasks.run_recycle_cleanup(db)
    ui_logger.info("Task recycle executed: %s", out["result"])
    return RedirectResponse(
        url=f"/system/tasks?batch={quote(out['result'])}", status_code=303
    )


@app.post("/system/tasks/backup/execute")
def execute_backup_task(db: Session = Depends(get_db)):
    try:
        out = _run_backup_now(db)
        result = f"backup created: {os.path.basename(out['path'])}"
    except Exception as exc:
        ui_logger.error("Task backup failed: %s", exc)
        result = f"error: {exc}"
    ui_logger.info("Task backup executed: %s", result)
    return RedirectResponse(
        url=f"/system/tasks?batch={quote(result)}", status_code=303
    )


@app.post("/system/tasks/scan/config")
def save_scan_config(
    scan_interval_hours: str = Form("0"),
    db: Session = Depends(get_db),
):
    try:
        interval = max(0, int(scan_interval_hours))
    except ValueError:
        interval = 0
    _set_setting(db, "scan_interval_hours", str(interval))
    db.commit()
    ui_logger.info("Scan interval set to %s hour(s)", interval)
    return RedirectResponse(url="/system/tasks?saved=1", status_code=303)


# -------------------------------------------------
# SYSTEM: BACKUPS (*arr-style, System -> Backups)
# -------------------------------------------------
# Backups are consistent SQLite snapshots (Online Backup API) packed as
# timestamped ZIPs in /data/backups. Restore is STAGED: the validated
# database is left as thresherr.db.pending_restore and applied on the next
# startup (see database._apply_pending_restore), so a stack restart is
# required to complete a restore. This avoids replacing a live WAL database
# behind running processes.

# -------------------------------------------------
# CONNECT (System -> Connect) — *arr style notifications
# -------------------------------------------------

def _connect_render_form(request, db, form: dict, is_edit: bool,
                         form_error: str | None = None):
    return render(
        request=request,
        name="system_connect.html",
        db=db,
        conns=None,
        form=form,
        is_edit=is_edit,
        form_error=form_error,
        events=connect.EVENTS,
    )


@app.get("/system/connect", response_class=HTMLResponse)
def system_connect(request: Request, db: Session = Depends(get_db)):
    """List configured connections."""
    return render(
        request=request,
        name="system_connect.html",
        db=db,
        conns=[connect.serialize(c) for c in connect.list_connections(db)],
        form=None,
        is_edit=False,
        form_error=None,
    )


@app.get("/system/connect/new", response_class=HTMLResponse)
def system_connect_new(request: Request, db: Session = Depends(get_db)):
    form = {
        "conn_id": 0,
        "name": "",
        "kind": "telegram",
        "enabled": True,
        "events": [],
        "config": {},
    }
    return _connect_render_form(request, db, form, is_edit=False)


@app.get("/system/connect/{conn_id}/edit", response_class=HTMLResponse)
def system_connect_edit(conn_id: int, request: Request,
                              db: Session = Depends(get_db)):
    conn = connect.get_connection(db, conn_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    s = connect.serialize(conn)
    form = {
        "conn_id": conn.id,
        "name": s["name"],
        "kind": s["kind"],
        "enabled": s["enabled"],
        "events": s["events"],
        "config": s["config"],
    }
    return _connect_render_form(request, db, form, is_edit=True)


@app.post("/system/connect/save")
def system_connect_save(
    request: Request,
    conn_id: int = Form(0),
    name: str = Form(""),
    kind: str = Form(""),
    enabled: str = Form("0"),
    events: list[str] = Form(default=[]),
    bot_token: str = Form(""),
    chat_id: str = Form(""),
    url: str = Form(""),
    script_path: str = Form(""),
    db: Session = Depends(get_db),
):
    form = {
        "conn_id": conn_id,
        "name": name.strip(),
        "kind": kind,
        "enabled": enabled == "1",
        "events": events,
        "config": {
            "bot_token": bot_token.strip(),
            "chat_id": chat_id.strip(),
            "url": url.strip(),
            "script_path": script_path.strip(),
        },
    }
    is_edit = conn_id > 0
    error = None
    if not form["name"]:
        error = "name_required"
    elif kind not in ("telegram", "webhook", "script"):
        error = "kind_invalid"
    elif not events:
        error = "events_required"
    elif kind == "telegram" and not (bot_token.strip() and chat_id.strip()):
        error = "telegram_fields"
    elif kind == "webhook" and not url.strip().lower().startswith(
        ("http://", "https://")
    ):
        error = "url_invalid"
    elif kind == "script" and not script_path.strip():
        error = "script_required"
    if error:
        return _connect_render_form(
            request, db, form, is_edit=is_edit, form_error=error
        )

    # Store only the fields of the selected kind (switching drops old ones)
    if kind == "telegram":
        config = {"bot_token": bot_token.strip(), "chat_id": chat_id.strip()}
    elif kind == "webhook":
        config = {"url": url.strip()}
    else:
        config = {"script_path": script_path.strip()}

    conn = connect.save_connection(
        db,
        conn_id=conn_id if is_edit else None,
        name=form["name"],
        kind=kind,
        enabled=form["enabled"],
        events=events,
        config=config,
    )
    db.commit()
    ui_logger.info("Connect saved: id=%s (%s, %s)", conn.id, form["name"], kind)
    return RedirectResponse(url="/system/connect?ok=connect_saved", status_code=303)


@app.post("/system/connect/{conn_id}/toggle")
def system_connect_toggle(conn_id: int, request: Request,
                                db: Session = Depends(get_db)):
    conn = connect.get_connection(db, conn_id)
    if conn:
        conn.enabled = not conn.enabled
        db.commit()
        ui_logger.info(
            "Connect toggled: id=%s -> enabled=%s", conn_id, conn.enabled
        )
    return RedirectResponse(url="/system/connect?ok=connect_toggled", status_code=303)


@app.post("/system/connect/{conn_id}/delete")
def system_connect_delete(conn_id: int, request: Request,
                                db: Session = Depends(get_db)):
    if connect.delete_connection(db, conn_id):
        db.commit()
        ui_logger.info("Connect deleted: id=%s", conn_id)
    return RedirectResponse(url="/system/connect?ok=connect_deleted", status_code=303)


@app.post("/system/connect/{conn_id}/test")
def system_connect_test(conn_id: int, request: Request,
                              db: Session = Depends(get_db)):
    result = connect.test_connection(db, conn_id)
    mtype = "success" if result["ok"] else "error"
    return RedirectResponse(
        url=f"/system/connect?msg={quote(result['message'])}&mtype={mtype}",
        status_code=303,
    )


@app.get("/system/backups", response_class=HTMLResponse)
def system_backups(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    fmt_dt = _make_fmt_dt(db)
    backup_list = backups.list_backups(backups.BACKUP_DIR)
    for b in backup_list:
        b["time_str"] = fmt_dt(datetime.fromtimestamp(b["mtime"]))
        b["size_str"] = backups.format_size(b["size"])
    return render(
        request=request,
        name="system_backups.html",
        db=db,
        **stats,
        backups=backup_list,
        backup_dir=backups.BACKUP_DIR,
        pending_restore=backups.pending_restore_exists(DB_PATH),
        interval_days=_get_setting(db, "backup_interval_days", "7"),
        retention=_get_setting(db, "backup_retention", "7"),
    )


@app.post("/system/backups/create")
def create_backup_route(db: Session = Depends(get_db)):
    try:
        _run_backup_now(db)
        return RedirectResponse(url="/system/backups?backup=ok", status_code=303)
    except Exception as exc:
        ui_logger.error("Backup creation failed: %s", exc)
        return RedirectResponse(
            url="/system/backups?error=backup_failed", status_code=303
        )


def _run_backup_now(db: Session) -> dict:
    """Create a backup and enforce retention; shared by UI and API."""
    path = backups.create_backup(DB_PATH, backups.BACKUP_DIR)
    try:
        retention = int(_get_setting(db, "backup_retention", "7") or "7")
    except ValueError:
        retention = 7
    removed = backups.enforce_retention(backups.BACKUP_DIR, retention)
    ui_logger.info(
        "Backup created: %s (retention removed %s)",
        os.path.basename(path),
        removed,
    )
    connect.fire_event(db, "BackupCompleted", {"file": os.path.basename(path)})
    return {"path": path, "removed": removed}


@app.post("/system/backups/settings")
def save_backup_settings(
    backup_interval_days: str = Form("7"),
    backup_retention: str = Form("7"),
    db: Session = Depends(get_db),
):
    try:
        interval = max(0, int(backup_interval_days))
    except ValueError:
        interval = 7
    try:
        retention = max(1, int(backup_retention))
    except ValueError:
        retention = 7
    _set_setting(db, "backup_interval_days", str(interval))
    _set_setting(db, "backup_retention", str(retention))
    db.commit()
    ui_logger.info(
        "Backup settings saved (interval=%s days, retention=%s)",
        interval,
        retention,
    )
    return RedirectResponse(url="/system/backups?saved=ok", status_code=303)


@app.get("/system/backups/{name}/download")
def download_backup_route(name: str):
    path = backups.safe_backup_path(backups.BACKUP_DIR, name)
    if not path:
        raise HTTPException(status_code=404, detail="Backup not found")
    return FileResponse(path, media_type="application/zip", filename=name)


@app.post("/system/backups/{name}/restore")
def restore_backup_route(name: str):
    try:
        pending = backups.stage_restore(backups.BACKUP_DIR, name, DB_PATH)
    except ValueError as exc:
        ui_logger.error("Restore rejected for %s: %s", name, exc)
        return RedirectResponse(
            url="/system/backups?error=restore_failed", status_code=303
        )
    ui_logger.warning(
        "Restore staged from %s -> %s (stack restart required)",
        name,
        pending,
    )
    return RedirectResponse(url="/system/backups?restore=ok", status_code=303)


@app.post("/system/backups/{name}/delete")
def delete_backup_route(name: str):
    if not backups.delete_backup(backups.BACKUP_DIR, name):
        raise HTTPException(status_code=404, detail="Backup not found")
    ui_logger.info("Backup deleted: %s", name)
    return RedirectResponse(url="/system/backups?delete=ok", status_code=303)


# -------------------------------------------------
# SETTINGS: GENERAL (Log level, like the *arr family)
# -------------------------------------------------

@app.get("/settings", include_in_schema=False)
def settings_redirect():
    """Legacy /settings -> General."""
    return RedirectResponse(url="/settings/general", status_code=303)


# -------------------------------------------------
# Settings: GENERAL (log level + security)
# -------------------------------------------------

@app.get("/settings/general", response_class=HTMLResponse)
def get_settings_general(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    return render(
        request=request,
        name="settings_general.html",
        db=db,
        **stats,
        log_level=get_log_level(),
        log_dir=LOG_DIR,
        api_key=get_api_key(db),
        auth_enabled_setting=_get_setting(db, "auth_enabled", "0"),
        auth_username=_get_setting(db, "auth_username", ""),
        whisper_base_url=_get_setting(db, "whisper_base_url", WHISPER_DEFAULT_URL),
    )


@app.post("/settings/general")
def save_settings_general(
    log_level: str = Form(...),
    auth_enabled: str = Form(None),
    auth_username: str = Form(""),
    auth_password: str = Form(""),
    whisper_base_url: str = Form(""),
    db: Session = Depends(get_db),
):
    try:
        applied = set_log_level(log_level)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid log level")
    ui_logger.info("Log level changed to %s (runtime, no restart)", applied)

    # Authentication (*arr style)
    username = auth_username.strip()
    _set_setting(db, "auth_username", username)
    if auth_password:
        _set_setting(db, "auth_password_hash", hash_password(auth_password))
        ui_logger.info("Auth password updated")

    has_credentials = bool(username) and bool(
        _get_setting(db, "auth_password_hash", "")
    )
    want_auth = auth_enabled == "1"
    if want_auth and has_credentials:
        _set_setting(db, "auth_enabled", "1")
        ui_logger.info("UI authentication ENABLED")
    else:
        _set_setting(db, "auth_enabled", "0")
        if want_auth and not has_credentials:
            ui_logger.warning(
                "Auth enable requested but username/password missing; keeping auth off"
            )

    # Whisper service (language auto-detect, optional)
    _set_setting(db, "whisper_base_url", whisper_base_url.strip())
    db.commit()
    return RedirectResponse(url="/settings/general", status_code=303)


# -------------------------------------------------
# Login / Logout
# -------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str = "",
    error: str = "",
):
    # Already authenticated? Go straight to the app
    db = SessionLocal()
    try:
        if _current_user(db, request) is not None:
            return RedirectResponse(url=next or "/", status_code=303)
    finally:
        db.close()
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "next": next if next.startswith("/") else "",
            "error": error,
            "t": i18n.translator(i18n.DEFAULT_LANGUAGE),
        },
    )


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
):
    db = SessionLocal()
    try:
        stored_hash = _get_setting(db, "auth_password_hash", "") or ""
        expected_user = _get_setting(db, "auth_username", "") or ""
        if (
            _get_setting(db, "auth_enabled", "0") == "1"
            and username == expected_user
            and stored_hash
            and verify_password(password, stored_hash)
        ):
            token = create_session(db)
            ui_logger.info("User logged in: %s", username)
            resp = RedirectResponse(
                url=next if next.startswith("/") else "/", status_code=303
            )
            resp.set_cookie(
                SESSION_COOKIE,
                token,
                max_age=SESSION_DAYS * 86400,
                httponly=True,
                samesite="lax",
                path="/",
            )
            return resp
    finally:
        db.close()

    ui_logger.warning("Failed login attempt for user: %s", username)
    return RedirectResponse(url="/login?error=invalid", status_code=303)


@app.post("/logout")
def logout_submit(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        db = SessionLocal()
        try:
            delete_session(db, token)
        finally:
            db.close()
    ui_logger.info("User logged out")
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.post("/settings/api-key/reset")
def reset_api_key_route(db: Session = Depends(get_db)):
    reset_api_key(db)
    return RedirectResponse(url="/settings/general", status_code=303)


# -------------------------------------------------
# Settings: INTEGRATIONS (Radarr / Sonarr)
# -------------------------------------------------

def _integrations_page(request: Request, db: Session, notice=None, plan=None,
                       result=None) -> HTMLResponse:
    stats = compute_global_stats(db)
    return render(
        request=request,
        name="settings_integrations.html",
        db=db,
        **stats,
        instances=arr_sync.instances_context(db),
        libraries=arr_sync.library_rows(db),
        webhook_url=(
            f"{request.base_url}api/webhooks/arr/"
            f"{arr_webhook.get_webhook_token(db)}"
        ),
        notice=notice,
        plan=plan,
        result=result,
        read_only=arr_sync.read_only(),
    )


@app.get("/settings/integrations", response_class=HTMLResponse)
def get_settings_integrations(request: Request, db: Session = Depends(get_db)):
    return _integrations_page(request, db)


@app.post("/settings/integrations")
async def save_settings_integrations(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    arr_sync.save_instances(db, form)
    ui_logger.info("Integrations config saved")
    return RedirectResponse(url="/settings/integrations", status_code=303)


@app.post("/settings/integrations/test", response_class=HTMLResponse)
async def test_settings_integrations(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    # Every button on the screen saves what was typed first: nobody types a URL
    # and then expects to be told there is no URL.
    arr_sync.save_instances(db, form)
    kind = form.get("test_kind") or arr_sync.ARR_KINDS[0]
    return _integrations_page(request, db, notice=arr_sync.describe_connection(db, kind))


@app.post("/settings/integrations/run", response_class=HTMLResponse)
async def run_settings_integrations(request: Request, db: Session = Depends(get_db)):
    """Preview or run the *arr sync. The HTTP work runs off the event loop."""
    form = await request.form()
    arr_sync.save_instances(db, form)
    if (form.get("mode") or "preview") == "apply":
        result = await run_in_threadpool(arr_sync.sync, db, False)
        return _integrations_page(request, db, result=result)
    plan = await run_in_threadpool(arr_sync.build_plan, db)
    return _integrations_page(request, db, plan=plan)


# -------------------------------------------------
# Settings: MEDIA MANAGEMENT (naming + recycle bin)
# -------------------------------------------------

# Default naming template, used by the preview and by template-mode libraries.
DEFAULT_NAMING_TEMPLATE = "{Title} ({Year}) [{Quality} {VideoCodec} {AudioLanguages}]"


def _naming_library_rows(db) -> list:
    """Each library with the naming model it uses, for the settings screen."""
    return [
        {"name": library.name, "mode": naming.library_naming_mode(library)}
        for library in db.query(models.Library).order_by(models.Library.name).all()
    ]


@app.post("/system/worker/pause")
def pause_worker(request: Request, db: Session = Depends(get_db)):
    _set_setting(db, "worker_paused", "1")
    db.commit()
    ui_logger.info("Worker paused via UI")
    return RedirectResponse(url=request.headers.get("referer", "/system/status"), status_code=303)


@app.post("/system/worker/resume")
def resume_worker(request: Request, db: Session = Depends(get_db)):
    _set_setting(db, "worker_paused", "0")
    db.commit()
    ui_logger.info("Worker resumed via UI")
    return RedirectResponse(url=request.headers.get("referer", "/system/status"), status_code=303)


@app.get("/settings/media-management", response_class=HTMLResponse)
def get_settings_media_management(
    request: Request, db: Session = Depends(get_db)
):
    stats = compute_global_stats(db)
    recycle_path = _get_setting(db, "recycle_bin_path", "/data/recycle_bin") or ""
    return render(
        request=request,
        name="settings_media_management.html",
        db=db,
        **stats,
        naming_enabled=_get_setting(db, "naming_enabled", "0"),
        naming_template=_get_setting(db, "naming_template", DEFAULT_NAMING_TEMPLATE),
        naming_libraries=_naming_library_rows(db),
        recycle_enabled=_get_setting(db, "recycle_bin_enabled", "0"),
        recycle_path=recycle_path,
        recycle_days=_get_setting(db, "recycle_bin_days", "7"),
        recycle_stats=_recycle_stats(recycle_path),
        auto_enqueue_spam=_get_setting(db, "auto_enqueue_spam", "0"),
        auto_resolve_und=_get_setting(db, "auto_resolve_und", "0"),
    )


@app.post("/settings/media-management")
def save_settings_media_management(
    naming_enabled: str = Form(None),
    naming_template: str = Form(""),
    recycle_bin_enabled: str = Form(None),
    recycle_bin_path: str = Form(""),
    recycle_bin_days: str = Form("7"),
    auto_enqueue_spam: str = Form(None),
    auto_resolve_und: str = Form(None),
    db: Session = Depends(get_db),
):
    _set_setting(db, "naming_enabled", "1" if naming_enabled else "0")
    _set_setting(db, "naming_template", naming_template)
    ui_logger.info(
        "Naming config saved (enabled=%s, template=%s)",
        bool(naming_enabled),
        naming_template,
    )
    try:
        recycle_days_int = max(1, int(recycle_bin_days))
    except ValueError:
        recycle_days_int = 7
    _set_setting(db, "recycle_bin_enabled", "1" if recycle_bin_enabled else "0")
    _set_setting(db, "recycle_bin_path", recycle_bin_path.strip())
    _set_setting(db, "recycle_bin_days", str(recycle_days_int))
    _set_setting(db, "auto_enqueue_spam", "1" if auto_enqueue_spam else "0")
    ui_logger.info(
        "Auto-enqueue spam-only config saved (enabled=%s)", bool(auto_enqueue_spam)
    )
    _set_setting(db, "auto_resolve_und", "1" if auto_resolve_und else "0")
    ui_logger.info(
        "Auto-resolve und config saved (enabled=%s)", bool(auto_resolve_und)
    )
    ui_logger.info(
        "Recycle bin config saved (enabled=%s, path=%s, days=%s)",
        bool(recycle_bin_enabled),
        recycle_bin_path.strip(),
        recycle_days_int,
    )
    db.commit()
    return RedirectResponse(url="/settings/media-management", status_code=303)


@app.get("/settings/naming/preview")
def naming_preview(template: str = ""):
    """Live preview for the naming template, using a sample movie in template
    mode's vocabulary (raw codecs, measured tier, "+" language separator)."""
    name = naming.build_output_name(
        template=template,
        title="Matrix Revolutions",
        year="2003",
        quality="1080p",
        video_codec="h264",
        audio_codecs="eac3",
        audio_languages="ES+EN",
        subtitle_languages="ES",
        container="mkv",
    )
    return {"name": name}


# -------------------------------------------------
# Settings: INTERFACE (language + date/time formats)
# -------------------------------------------------

@app.get("/settings/interfaz", response_class=HTMLResponse)
def get_settings_interfaz(request: Request, db: Session = Depends(get_db)):
    stats = compute_global_stats(db)
    return render(
        request=request,
        name="settings_interfaz.html",
        db=db,
        **stats,
        date_format=_get_setting(db, "date_format", "iso"),
        time_format=_get_setting(db, "time_format", "24"),
        week_start=_get_setting(db, "week_start", "monday"),
    )


@app.post("/settings/interfaz")
def save_settings_interfaz(
    ui_language: str = Form(None),
    date_format: str = Form("iso"),
    time_format: str = Form("24"),
    week_start: str = Form("monday"),
    db: Session = Depends(get_db),
):
    if ui_language and i18n.is_valid_language(ui_language):
        _set_setting(db, "ui_language", ui_language)
        ui_logger.info("UI language changed to %s (runtime, no restart)", ui_language)

    if date_format in DATE_FORMATS:
        _set_setting(db, "date_format", date_format)
    if time_format in TIME_FORMATS:
        _set_setting(db, "time_format", time_format)
    if week_start in ("monday", "sunday"):
        _set_setting(db, "week_start", week_start)
    ui_logger.info(
        "Interface settings saved (lang=%s, date=%s, time=%s, week=%s)",
        ui_language,
        date_format,
        time_format,
        week_start,
    )
    db.commit()
    return RedirectResponse(url="/settings/interfaz", status_code=303)

# Ensure an API key exists from the very first run (Settings -> General -> Security)
_bootstrap_db = SessionLocal()
try:
    get_api_key(_bootstrap_db)
finally:
    _bootstrap_db.close()
