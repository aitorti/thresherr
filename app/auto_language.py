"""Automatic resolution of 'und' tracks in the background (Whisper + fastText)."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import urllib.request

import language_detect
from logging_setup import get_logger

logger = get_logger("auto_language")

WHISPER_DEFAULT_URL = "http://whisper:8000/v1"
WHISPER_SAMPLE_SECONDS = 45


def _probe_duration(file_path: str):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", file_path],
            capture_output=True, text=True, timeout=30,
        )
        return float(json.loads(result.stdout)["format"]["duration"])
    except Exception:
        return None


def _extract_sample(file_path: str, stream_index: int, offset: float, out: str) -> bool:
    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", str(offset), "-i", file_path,
             "-map", f"0:{stream_index}", "-t", str(WHISPER_SAMPLE_SECONDS), "-vn",
             "-ac", "1", "-ar", "16000", "-f", "mp3", out],
            capture_output=True, text=True, timeout=90,
        )
        return result.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0
    except Exception:
        return False


def _whisper_transcribe(sample: str, base_url: str):
    try:
        boundary = "----thresherr" + secrets.token_hex(8)
        with open(sample, "rb") as fh:
            audio = fh.read()
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="sample.mp3"\r\n'
            f"Content-Type: audio/mpeg\r\n\r\n"
        ).encode() + audio + (
            f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="model"\r\n\r\n'
            f"Systran/faster-whisper-small\r\n"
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
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        logger.warning("Whisper transcription failed: %s", exc)
        return None


def detect_audio_language(file_path: str, stream_index: int, base_url: str):
    """Detect an audio stream's language with up to 3 Whisper samples."""
    if not base_url:
        return None
    sample = f"/tmp/thresherr_auto_und_{os.getpid()}_{stream_index}.mp3"
    try:
        duration = _probe_duration(file_path)
        fractions = (0.2, 0.5, 0.8) if (duration and duration > 600) else (0.2,)
        votes = {}
        results = []
        for pos, fraction in enumerate(fractions):
            if pos == 2 and len(results) == 2 and results[0] == results[1] and results[0]:
                break
            offset = fraction * duration if duration else 0.0
            if not _extract_sample(file_path, stream_index, offset, sample):
                results.append(None)
                continue
            data = _whisper_transcribe(sample, base_url)
            raw = (data or {}).get("language")
            text = ((data or {}).get("text") or "").strip()
            lang = language_detect._normalize_lang(raw) if (data and text) else None
            results.append(lang)
            if lang:
                votes[lang] = votes.get(lang, 0) + 1
        if not votes:
            return None
        ranked = sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))
        if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
            return ranked[0][0]
        return None
    finally:
        try:
            if os.path.exists(sample):
                os.remove(sample)
        except OSError:
            pass


def resolve_und_for_media(media, db, base_url: str) -> bool:
    """Resolve und audio/subtitle tracks on one file, saving stream overrides."""
    from worker import inspect_file  # lazy: worker imports scanner/tasks
    try:
        inspection = inspect_file(media)
    except Exception as exc:
        logger.warning("Auto-und ffprobe failed for media id=%s: %s", media.id, exc)
        return False

    detected_audio = {}
    for stream in inspection.get("audio_streams", []):
        if (stream.get("language") or "und") != "und":
            continue
        lang = detect_audio_language(media.full_path, stream["index"], base_url)
        if lang:
            detected_audio[str(stream["index"])] = lang
            logger.info("Auto-und audio media id=%s stream #%s -> %s",
                        media.id, stream["index"], lang)

    detected_sub = {}
    for stream in inspection.get("subtitle_streams", []):
        if (stream.get("language") or "und") != "und":
            continue
        if stream.get("codec") not in ("subrip", "ass", "vtt", "srt"):
            continue
        det = language_detect.detect_subtitle_language_fasttext(media.full_path)
        if det:
            detected_sub[str(stream["index"])] = det[0]["language"]
            logger.info("Auto-und subtitle media id=%s stream #%s -> %s",
                        media.id, stream["index"], det[0]["language"])
        break

    if not detected_audio and not detected_sub:
        return False

    overrides = {}
    if media.stream_overrides:
        try:
            overrides = json.loads(media.stream_overrides)
        except Exception:
            overrides = {}
    overrides.setdefault("audio", {}).update(detected_audio)
    overrides.setdefault("subtitle", {}).update(detected_sub)
    media.stream_overrides = json.dumps(overrides)

    if detected_audio:
        media.audio_languages = language_detect._apply_to_summary(
            media.audio_languages, list(detected_audio.values())
        )
    if detected_sub:
        media.subtitle_languages = language_detect._apply_to_summary(
            media.subtitle_languages, list(detected_sub.values())
        )
    db.commit()
    logger.info("Auto-und resolved media_file id=%s audio=%s subtitle=%s",
                media.id, detected_audio, detected_sub)
    return True


def auto_resolve_und(db, base_url: str | None = None) -> int:
    """Background pass over pending files whose summary still has 'und'."""
    import models
    from logging_setup import get_logger as _lg  # noop; keep imports local/simple
    if base_url is None:
        base_url = WHISPER_DEFAULT_URL
    files = [
        mf for mf in db.query(models.MediaFile)
        .filter(models.MediaFile.status == "pending").all()
        if language_detect.has_und_in_summary(mf)
    ]
    resolved = 0
    for media in files:
        try:
            if resolve_und_for_media(media, db, base_url):
                resolved += 1
        except Exception:
            db.rollback()
            logger.exception("Auto-und failed for media_file id=%s", media.id)
    return resolved
