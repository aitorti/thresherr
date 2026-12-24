#!/usr/bin/env python3
"""Simulated worker protocol tests (no real media jobs, disposable SQLite DB).

Covers: pause/resume respecting claim, lease expiry -> requeue, fail ->
automatic retry, retry exhaustion, complete, and history bookkeeping.
Run inside the app container:
    THRESHERR_DB_PATH=/tmp/thresherr_test_phase2.db python3 tests/test_phase2_protocol.py
"""
import json
import os
import sys
import tempfile
import shutil
from datetime import datetime, timedelta, timezone

# Use a disposable database before importing database/models/main.
if not os.environ.get("THRESHERR_DB_PATH", "").startswith("/tmp/"):
    os.environ["THRESHERR_DB_PATH"] = tempfile.mktemp(prefix="thresherr_test_protocol_", suffix=".db")
DB_PATH = os.environ["THRESHERR_DB_PATH"]

sys.path.insert(0, "/app")

from database import engine, SessionLocal
import models
import main
import job_queue
import settings

models.Base.metadata.create_all(bind=engine)

PASS = 0

def check(cond, label):
    global PASS
    if not cond:
        raise AssertionError(label)
    PASS += 1
    print("PASS:", label)

def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)

# Fake inspection/plan so tests never touch ffprobe or media files.
FAKE_INSPECTION = {
    "container": "matroska",
    "duration": 100.0,
    "video": {"codec": "h264", "width": 1920, "height": 1080, "bitrate": 5_000_000},
    "audio_streams": [{"index": 1, "language": "spa", "codec": "eac3", "channels": 6}],
    "subtitle_streams": [],
    "metadata_spam": [],
}

def fake_inspect(media):
    return FAKE_INSPECTION

def fake_plan(media, profile, inspection, accel=None):
    return {
        "version": 2,
        "container": "mkv",
        "video": {"action": "copy", "codec": "h264", "width": 1920, "height": 1080},
        "audio": {"strategy": "cleanup", "streams": [
            {"index": 1, "language": "spa", "codec": "eac3", "channels": 6, "action": "copy"}
        ]},
        "subtitles": {"strategy": "cleanup", "streams": []},
        "input": {"path": media.full_path, "container": "matroska", "duration": 100.0},
        "metadata": {"cleanup": True, "spam": []},
        "warnings_expected": [],
    }

main.job_engine.inspect_file = fake_inspect
main.job_engine.build_job_plan = fake_plan

media_root = tempfile.mkdtemp(prefix="thresherr_test_media_")
temp_root = tempfile.mkdtemp(prefix="thresherr_test_temp_")
try:
    db = SessionLocal()
    profile = models.Profile(
        name="test", video_codec="h264", container="mkv", video_max_res=1080,
        video_max_bitrate=0, audio_codec="eac3", audio_def_language="spa",
        audio_languages="spa,eng", subtitle_codec="subrip",
        subtitle_def_language="spa", subtitle_languages="spa,eng",
        subtitle_types="full,forced",
    )
    db.add(profile); db.flush()
    library = models.Library(name="test-lib", media_path=media_root, temp_path=temp_root,
                             profile_id=profile.id, arr_instance_id=None)
    db.add(library); db.flush()

    def make_media(name, status="pending"):
        path = os.path.join(media_root, name)
        with open(path, "wb") as fh:
            fh.write(b"x")
        m = models.MediaFile(file_name=name, full_path=path, library_id=library.id,
                             status=status, size_original=1, size_final=None)
        db.add(m); db.flush()
        return m

    media_pause = make_media("pause-test.mkv")
    media_lease = make_media("lease-test.mkv")
    media_fail = make_media("fail-test.mkv")
    db.commit()

    # Register a worker (real endpoint function; no HTTP server needed).
    reg = main.worker_register(payload={"name": "test-worker", "version": "test",
                                       "capabilities": {"accel": {"effective": "cpu"}}},
                               db=db, _=None)
    worker = db.query(models.Worker).filter(models.Worker.id == reg["worker_id"]).first()
    check(worker is not None and reg["token"], "worker registered with token")

    # --- 0) Heartbeat metrics are stored on the worker row ---
    metrics_resp = main.worker_heartbeat(
        payload={"status": "idle", "metrics": {"jobs_completed": 3, "jobs_failed": 1, "last_error": "sim"}},
        db=db, worker=worker,
    )
    db.refresh(worker)
    stored_metrics = json.loads(worker.metrics or "{}")
    check(metrics_resp.get("ok") is True, "heartbeat returns ok")
    check(stored_metrics.get("jobs_completed") == 3 and stored_metrics.get("jobs_failed") == 1,
          "heartbeat stores worker metrics")
    check(stored_metrics.get("last_error") == "sim", "heartbeat stores last_error metric")

    # --- 1) Pause/resume: while paused, claim returns 204 and leaves media queued ---
    settings.set_setting(db, "worker_paused", "1"); db.commit()
    media_pause.status = "queued"; db.commit()
    resp = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
    check(getattr(resp, "status_code", None) == 204, "paused worker claim returns 204")
    db.refresh(media_pause)
    check(media_pause.status == "queued", "paused claim leaves media queued")
    settings.set_setting(db, "worker_paused", "0"); db.commit()
    job1 = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
    check(isinstance(job1, dict) and job1.get("job_id"), "resumed claim returns job")
    db.refresh(media_pause)
    check(media_pause.status == "processing", "claimed media becomes processing")
    check(media_pause.id == job1["media_id"], "claimed media is the queued one")
    # complete it cleanly
    comp = main.worker_complete(job1["job_id"], payload={
        "verification": "ok", "final_path": media_pause.full_path,
        "file_name": media_pause.file_name, "size_final": 1,
        "observed_mtime": 1.0, "metadata": {"video_codec": "h264", "resolution": "1080p"},
    }, db=db, worker_row=worker)
    check(comp.get("ok") is True, "complete endpoint succeeds")
    db.refresh(media_pause)
    check(media_pause.status == "completed", "media completed after complete")

    # --- 2) Lease expiry -> expired job + media requeued + new claim ---
    media_lease.status = "queued"; db.commit()
    job2 = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
    check(isinstance(job2, dict), "claim for lease test")
    old_job = db.query(models.Job).filter(models.Job.id == job2["job_id"]).first()
    old_job.lease_expires_at = now() - timedelta(minutes=1)
    db.commit()
    job3 = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
    db.refresh(old_job)
    check(old_job.status == "expired", "expired lease marks old job expired")
    check(isinstance(job3, dict) and job3["job_id"] != job2["job_id"], "new claim after lease expiry")
    db.refresh(media_lease)
    check(media_lease.status == "processing", "media requeued then reclaimed")

    # --- 3) Fail + automatic retry (up to MAX_AUTO_RETRIES) ---
    current_job = job3
    fail_resp = main.worker_fail(current_job["job_id"], payload={
        "error": "simulated failure", "verification": "failed: simulated"
    }, db=db, worker_row=worker)
    check(fail_resp.get("ok") is True, "fail endpoint succeeds")
    db.refresh(media_lease)
    check(media_lease.status == "failed", "media is failed after fail")
    check(media_lease.next_retry_at is not None, "failed media schedules next retry")
    check(media_lease.retry_count == 0, "first failure leaves retry_count at 0")
    db.refresh(old_job)
    # Force the retry delay to elapse and claim again.
    media_lease.next_retry_at = now() - timedelta(seconds=1); db.commit()
    retry_job = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
    check(isinstance(retry_job, dict), "retry claim returns job")
    db.refresh(media_lease)
    check(media_lease.retry_count == 1, "auto retry increments retry_count to 1")
    check(media_lease.status == "processing", "retried media is processing")

    # Fail second and third times to exhaust retries.
    for expected_count in (1, 2):
        main.worker_fail(retry_job["job_id"], payload={"error": "sim fail"}, db=db, worker_row=worker)
        db.refresh(media_lease)
        if expected_count < 2:
            check(media_lease.next_retry_at is not None, "retry 2 scheduled before exhaustion")
            media_lease.next_retry_at = now() - timedelta(seconds=1); db.commit()
            retry_job = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
            check(isinstance(retry_job, dict), "second retry claim returns job")
            db.refresh(media_lease)
            check(media_lease.retry_count == 2, "retry_count reaches 2")
    db.refresh(media_lease)
    check(media_lease.status == "failed", "exhausted retries leave media failed")
    check(media_lease.next_retry_at is None, "exhausted retries clear next_retry_at")
    no_job = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
    check(getattr(no_job, "status_code", None) == 204, "no claim after retry exhaustion")

    # --- History bookkeeping ---
    hist_count = db.query(models.JobHistory).filter(models.JobHistory.media_file_id == media_lease.id).count()
    check(hist_count >= 3, "job_history records failures")

    # --- 4) Path mappings for remote workers ---
    worker.capabilities = json.dumps({
        "accel": {"effective": "cpu"},
        "path_mappings": {media_root: "/remote/media", temp_root: "/remote/tmp"},
    })
    db.commit()
    media_map = make_media("mapped-test.mkv")
    mapped_orig_path = media_map.full_path
    media_map.status = "queued"; db.commit()
    job_map = main.worker_claim(payload={"wait_seconds": 0}, wait=0, db=db, worker=worker)
    check(isinstance(job_map, dict), "mapped claim returns job")
    check(job_map["input_path"] == "/remote/media/mapped-test.mkv", "input_path mapped to worker namespace")
    check(job_map["temp_path"] == "/remote/tmp", "temp_path mapped to worker namespace")
    check(job_map["output_path"] == "/remote/media/mapped-test.mkv", "output_path mapped to worker namespace")
    check(job_map["job_plan"]["input"]["path"] == "/remote/media/mapped-test.mkv", "plan input path mapped")
    comp_map = main.worker_complete(job_map["job_id"], payload={
        "verification": "ok", "final_path": "/remote/media/mapped-test.mkv",
        "file_name": "mapped-test.mkv", "size_final": 1, "observed_mtime": 1.0,
        "metadata": {"video_codec": "h264", "resolution": "1080p"},
    }, db=db, worker_row=worker)
    check(comp_map.get("ok") is True, "mapped complete succeeds")
    db.refresh(media_map)
    check(media_map.full_path == mapped_orig_path, "complete maps final_path back to orchestrator path")

    db.close()
    print(f"ALL {PASS} CHECKS PASS")
finally:
    try: os.remove(DB_PATH)
    except OSError: pass
    shutil.rmtree(media_root, ignore_errors=True)
    shutil.rmtree(temp_root, ignore_errors=True)
