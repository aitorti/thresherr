#!/usr/bin/env python3
"""Thresherr Phase 2 HTTP worker agent (no database access).

Registers with the orchestrator, long-polls for jobs, executes the resolved
job_plan locally, reports progress and finalizes the output on this filesystem.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import engine
import hwaccel
import metadata_probe

logger = logging.getLogger("thresherr.worker_agent")

ORCHESTRATOR_URL = os.environ.get("THRESHERR_ORCHESTRATOR_URL", "http://app:8000").rstrip("/")
API_KEY = os.environ.get("THRESHERR_API_KEY", "")
WORKER_NAME = os.environ.get("THRESHERR_WORKER_NAME") or socket.gethostname()
TOKEN_FILE = os.environ.get("THRESHERR_WORKER_TOKEN_FILE", "/tmp/thresherr_worker_token")
HEARTBEAT_INTERVAL = int(os.environ.get("THRESHERR_WORKER_HEARTBEAT", "10"))
CLAIM_WAIT = int(os.environ.get("THRESHERR_WORKER_CLAIM_WAIT", "25"))
VERSION = "2.0"

METRICS = {
    "jobs_completed": 0,
    "jobs_failed": 0,
    "last_job_id": None,
    "last_completed_at": None,
    "last_failed_at": None,
    "last_error": None,
}


def _utc_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _mark_failed(job_id, error):
    METRICS["jobs_failed"] = int(METRICS.get("jobs_failed", 0)) + 1
    METRICS["last_job_id"] = job_id
    METRICS["last_failed_at"] = _utc_iso()
    METRICS["last_error"] = str(error)[:500]


def _mark_completed(job_id):
    METRICS["jobs_completed"] = int(METRICS.get("jobs_completed", 0)) + 1
    METRICS["last_job_id"] = job_id
    METRICS["last_completed_at"] = _utc_iso()
    METRICS["last_error"] = None


class AuthError(Exception):
    pass


def _request(method, path, payload=None, headers=None, timeout=30):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(ORCHESTRATOR_URL + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                body = json.loads(raw) if raw else None
            except Exception:
                body = raw.decode("utf-8", errors="replace")
            return resp.status, body
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw) if raw else None
        except Exception:
            body = raw.decode("utf-8", errors="replace")[:300]
        return exc.code, body


def _path_mappings_from_env():
    raw = os.environ.get("THRESHERR_PATH_MAPPINGS", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception as exc:
        logger.warning("Invalid THRESHERR_PATH_MAPPINGS JSON: %s", exc)
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for src, dst in data.items():
        if isinstance(src, str) and isinstance(dst, str) and src and dst:
            out[src.rstrip("/") or "/"] = dst.rstrip("/") or "/"
    return out


def _probe_capabilities():
    requested = hwaccel.requested_accel()
    ok, detail = hwaccel.probe(requested)
    effective = requested if ok else "cpu"
    engine.ACCEL = effective
    return {
        "accel": {"requested": requested, "effective": effective, "ok": ok, "detail": detail},
        "version": VERSION,
        "path_mappings": _path_mappings_from_env(),
    }


def _load_token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def _save_token(token):
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.chmod(TOKEN_FILE, 0o600)
    except OSError as exc:
        logger.warning("Could not persist worker token: %s", exc)


def heartbeat(token, caps, active_job_id=None):
    payload = {
        "status": "busy" if active_job_id else "idle",
        "version": VERSION,
        "capabilities": caps,
        "metrics": dict(METRICS),
    }
    if active_job_id is not None:
        payload["active_job_id"] = active_job_id
    st, data = _request("POST", "/api/worker/heartbeat", payload, {"X-Worker-Token": token}, timeout=15)
    if st == 401:
        raise AuthError("worker token rejected")
    if st != 200:
        logger.warning("heartbeat failed: HTTP %s %s", st, data)
    return st == 200


def register(caps=None):
    if not API_KEY:
        raise RuntimeError("THRESHERR_API_KEY is required to register the worker")
    caps = caps or _probe_capabilities()
    st, data = _request(
        "POST",
        "/api/worker/register",
        {"name": WORKER_NAME, "version": VERSION, "capabilities": caps, "metrics": dict(METRICS)},
        {"X-Api-Key": API_KEY},
    )
    if st != 200:
        raise RuntimeError(f"worker registration failed: HTTP {st} {data}")
    token = data["token"]
    _save_token(token)
    logger.info("Registered worker id=%s name=%s", data.get("worker_id"), WORKER_NAME)
    return token, caps


def ensure_token():
    caps = _probe_capabilities()
    token = _load_token()
    if token:
        try:
            if heartbeat(token, caps):
                return token, caps
        except AuthError:
            token = None
    return register(caps)


def _heartbeat_loop(token, job_id, caps, stop):
    while not stop.wait(HEARTBEAT_INTERVAL):
        try:
            heartbeat(token, caps, active_job_id=job_id)
        except AuthError:
            logger.warning("heartbeat rejected while running job %s", job_id)
        except Exception as exc:
            logger.warning("heartbeat error while running job %s: %s", job_id, exc)


class ProgressReporter:
    def __init__(self, job_id, token):
        self.job_id = job_id
        self.token = token
        self.last = 0.0

    def __call__(self, pct, speed, eta_s, fps):
        now = time.monotonic()
        if pct is not None and pct < 100 and now - self.last < 1.0:
            return
        self.last = now
        try:
            st, data = _request(
                "POST",
                f"/api/worker/jobs/{self.job_id}/progress",
                {"pct": pct, "speed": speed, "eta_s": eta_s, "fps": fps},
                {"X-Worker-Token": self.token},
                timeout=10,
            )
            if st != 200:
                logger.warning("progress failed for job %s: HTTP %s %s", self.job_id, st, data)
        except Exception as exc:
            logger.warning("progress send failed for job %s: %s", self.job_id, exc)


def _remove_file(path):
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.warning("Could not remove temp file %s: %s", path, exc)


def _report_fail(job_id, token, error, verification="failed"):
    try:
        st, data = _request(
            "POST",
            f"/api/worker/jobs/{job_id}/fail",
            {"error": error, "verification": verification},
            {"X-Worker-Token": token},
            timeout=15,
        )
        logger.info("Reported failure for job %s: HTTP %s", job_id, st)
    except Exception as exc:
        logger.warning("Could not report failure for job %s: %s", job_id, exc)


def run_job(job, token, caps):
    job_id = job["job_id"]
    plan = job["job_plan"]
    input_path = job["input_path"]
    temp_dir = job["temp_path"]
    output_path = job.get("output_path") or input_path
    recycle = job.get("recycle") or {}
    stop = threading.Event()
    hb_thread = threading.Thread(
        target=_heartbeat_loop, args=(token, job_id, caps, stop), daemon=True
    )
    hb_thread.start()
    temp_output = None
    try:
        logger.info("Job %s started: media=%s (%s)", job_id, job.get("media_id"), job.get("file_name"))
        total_duration = engine._safe_float((plan.get("input") or {}).get("duration"))
        temp_output = engine.execute_job_plan(
            plan,
            input_path=input_path,
            temp_dir=temp_dir,
            progress_cb=ProgressReporter(job_id, token),
            total_duration=total_duration,
        )
        verification = engine.verify_result(temp_output, plan)
        logger.info("Job %s verification: %s", job_id, verification)
        if verification != "ok":
            _remove_file(temp_output)
            _mark_failed(job_id, verification)
            _report_fail(job_id, token, verification, verification)
            return
        if recycle.get("enabled") and recycle.get("path"):
            parked = engine.move_to_recycle_bin(input_path, recycle["path"])
            logger.info("Job %s original moved to recycle bin: %s", job_id, parked)
        engine.safe_replace_cross_fs(input_path, temp_output, dest_path=output_path)
        if output_path != input_path and os.path.exists(input_path):
            try:
                os.remove(input_path)
            except OSError as exc:
                logger.warning("Could not remove superseded original %s: %s", input_path, exc)
        temp_output = None
        meta = metadata_probe.get_video_metadata(output_path)
        st = os.stat(output_path)
        payload = {
            "verification": "ok",
            "final_path": output_path,
            "file_name": os.path.basename(output_path),
            "size_final": st.st_size,
            "observed_mtime": st.st_mtime,
            "metadata": meta,
        }
        code, data = _request(
            "POST",
            f"/api/worker/jobs/{job_id}/complete",
            payload,
            {"X-Worker-Token": token},
            timeout=60,
        )
        if code != 200:
            logger.error("complete failed for job %s: HTTP %s %s", job_id, code, data)
        else:
            _mark_completed(job_id)
            logger.info("Job %s completed", job_id)
    except Exception as exc:
        logger.exception("Job %s failed", job_id)
        _remove_file(temp_output)
        _mark_failed(job_id, f"worker exception: {exc}")
        _report_fail(job_id, token, f"worker exception: {exc}", "failed: worker exception")
    finally:
        stop.set()
        hb_thread.join(timeout=2)


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s|%(levelname)s|worker-agent|%(message)s",
    )
    if "--register-only" in sys.argv:
        ensure_token()
        print("worker handshake ok")
        return
    token = None
    caps = _probe_capabilities()
    while True:
        try:
            if token is None:
                token, caps = ensure_token()
                logger.info("Worker %s connected to %s", WORKER_NAME, ORCHESTRATOR_URL)
            st, job = _request(
                "POST",
                f"/api/worker/claim?wait={CLAIM_WAIT}",
                {"wait_seconds": CLAIM_WAIT},
                {"X-Worker-Token": token},
                timeout=CLAIM_WAIT + 15,
            )
            if st == 401:
                raise AuthError("worker token rejected")
            if st == 204 or not job:
                try:
                    heartbeat(token, caps)
                except AuthError:
                    token = None
                continue
            if st != 200:
                logger.warning("claim failed: HTTP %s %s", st, job)
                time.sleep(2)
                continue
            run_job(job, token, caps)
        except AuthError:
            logger.warning("Worker token rejected; re-registering")
            token = None
            time.sleep(1)
        except Exception:
            logger.exception("worker loop error")
            time.sleep(2)


if __name__ == "__main__":
    main()
