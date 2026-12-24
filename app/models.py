from sqlalchemy import (
    Column,
    Integer,
    String,
    ForeignKey,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Text
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from database import Base


# --------------------
# Profiles
# --------------------
class Profile(Base):
    __tablename__ = "profiles"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)

    # Video rules
    video_codec = Column(String, nullable=False)
    container = Column(String, nullable=False)
    video_max_res = Column(Integer, nullable=False)
    video_max_bitrate = Column(Integer, nullable=False)

    # Audio rules
    audio_codec = Column(String, nullable=False)
    audio_def_language = Column(String, nullable=True)
    audio_languages = Column(String, nullable=True)  # comma-separated whitelist

    # Subtitle rules
    subtitle_codec = Column(String, nullable=False)
    subtitle_def_language = Column(String, nullable=True)
    subtitle_languages = Column(String, nullable=True)  # comma-separated whitelist
    # comma-separated type whitelist: full,forced,sdh,cc (empty = all types)
    subtitle_types = Column(String, nullable=True)

    libraries = relationship(
        "Library",
        back_populates="profile",
        cascade="all, delete-orphan"
    )


# --------------------
# Libraries
# --------------------
class Library(Base):
    __tablename__ = "libraries"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)

    media_path = Column(String, nullable=False)
    temp_path = Column(String, nullable=False)

    profile_id = Column(Integer, ForeignKey("profiles.id"), nullable=False)
    profile = relationship("Profile", back_populates="libraries")

    # *arr instance this library belongs to (a connections row of kind
    # radarr/sonarr). NULL = Thresherr tells *arr nothing about this library.
    arr_instance_id = Column(Integer, nullable=True)

    media_files = relationship(
        "MediaFile",
        back_populates="library",
        cascade="all, delete-orphan"
    )


# --------------------
# Media files (worker subject)
# --------------------
class MediaFile(Base):
    __tablename__ = "media_files"

    id = Column(Integer, primary_key=True, index=True)

    # Identity
    file_name = Column(String, nullable=False)
    full_path = Column(String, unique=True, nullable=False)

    # Identity of the file on disk: it survives a rename, so a file renamed by
    # another tool (*arr) is recognised instead of looking like "deleted file +
    # brand new file". Both values come straight from os.stat().
    disk_dev = Column(BigInteger, nullable=True)
    disk_ino = Column(BigInteger, nullable=True)

    library_id = Column(Integer, ForeignKey("libraries.id"), nullable=False)
    library = relationship("Library", back_populates="media_files")

    # --------------------
    # State machine
    # --------------------
    status = Column(String, nullable=False, default="pending")
    # Contractual values:
    # pending | queued | processing | completed | failed

    # --------------------
    # Timestamps (traceability)
    # Naive UTC (SQLite-compatible); rendered in Europe/Madrid by the UI.
    # --------------------
    created_at = Column(DateTime, server_default=func.now())
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    # --------------------
    # Technical metadata (SUMMARY ONLY, UI/cache)
    # The worker MUST NOT trust these for decisions
    # --------------------
    video_codec = Column(String, nullable=True)
    resolution = Column(String, nullable=True)
    video_bitrate = Column(BigInteger, nullable=True)
    audio_codec = Column(String, nullable=True)
    audio_languages = Column(String, nullable=True)
    subtitle_codec = Column(String, nullable=True)
    subtitle_languages = Column(String, nullable=True)
    subtitle_types = Column(String, nullable=True)
    # JSON list of spam/signature findings detected by the scanner, or NULL.
    metadata_spam = Column(Text, nullable=True)
    # Set (naive UTC) when a scan detected this file was REPLACED in place
    # (same full_path, different size). The summary above was refreshed
    # automatically; re-processing stays a manual decision. Cleared by the
    # manual "refresh metadata" action.
    source_changed_at = Column(DateTime, nullable=True)
    # JSON string containing per-stream manual overrides (UI only)
    stream_overrides = Column(Text, nullable=True)

    # --------------------
    # Space tracking
    # --------------------
    size_original = Column(BigInteger, nullable=True)
    size_final = Column(BigInteger, nullable=True)
    # mtime of the file at full_path as we last saw it (scan probe, manual
    # refresh, or the worker right after writing the output). Lets a scan
    # detect an in-place replacement even when the size did not change.
    observed_mtime = Column(Float, nullable=True)
    # Version of the extractor/classifier that produced the summary above. A
    # scan re-reads every card whose value differs from the code's current
    # SUMMARY_VERSION, once, so a rule change reaches the whole library.
    summary_version = Column(Integer, nullable=True)
    # Set when the file could not be read at all (corrupt or truncated
    # container). Cleared as soon as a probe succeeds. It keeps the entry
    # visible and flagged instead of silently ignoring the file.
    unreadable_at = Column(DateTime, nullable=True)

    # --------------------
    # Worker planning & verification
    # --------------------
    job_plan = Column(
        Text,
        nullable=True
    )
    # JSON/text describing WHAT the worker decided to do:
    # - transcode video (why)
    # - remux container
    # - audio streams kept / transcoded / removed
    # - subtitle streams kept / removed
    # - expected warnings

    verification_result = Column(
        Text,
        nullable=True
    )
    # Result of post-processing verification:
    # - "ok"
    # - "failed: <reason>"

    # --------------------
    # Worker diagnostics
    # --------------------
    warnings = Column(
        Text,
        nullable=True
    )
    # Non-blocking issues:
    # - missing audio languages
    # - missing subtitle languages

    last_error = Column(
        Text,
        nullable=True
    )
    # Automatic retry state for failed jobs.
    retry_count = Column(Integer, nullable=True, default=0)
    next_retry_at = Column(DateTime, nullable=True)
    # Blocking error message if status == failed


# --------------------
# Live encode progress (processing rows only, UI polling)
# Written by the worker every ~1s while ffmpeg runs; cleared as soon as the
# job finishes or fails. Only meaningful while status == 'processing'.
# --------------------
    progress_pct = Column(Float, nullable=True)          # 0..100
    progress_speed = Column(Float, nullable=True)        # ffmpeg speed (x realtime)
    progress_eta_s = Column(Integer, nullable=True)      # seconds remaining
    progress_fps = Column(Float, nullable=True)          # current encoding fps
    progress_updated_at = Column(DateTime, nullable=True)


# --------------------
# Logs (*arr-style, System -> Logs UI)
# --------------------
class Log(Base):
    __tablename__ = "logs"

    id = Column(Integer, primary_key=True, index=True)
    # Naive UTC timestamp (SQLite-friendly), rendered in Europe/Madrid in the UI
    time = Column(DateTime, nullable=False, index=True)
    # TRACE | DEBUG | INFO | WARN | ERROR | FATAL
    level = Column(String, nullable=False, index=True)
    logger = Column(String, nullable=False)
    message = Column(Text, nullable=False)
    exception = Column(Text, nullable=True)


# --------------------
# Settings (key/value, e.g. log_level)
# --------------------
class Setting(Base):
    __tablename__ = "settings"

    key = Column(String, primary_key=True)
    value = Column(String, nullable=True)


# --------------------
# Connect / notifications (*arr style, System -> Connect)
# --------------------
class Connection(Base):
    __tablename__ = "connections"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    # telegram | webhook | script
    kind = Column(String, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    # JSON list of subscribed events (e.g. ["JobCompleted", "JobFailed"])
    events = Column(Text, nullable=False, default="[]")
    # JSON dict with the kind-specific config (bot_token/chat_id, url, path)
    config = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, nullable=True)


# --------------------
# UI sessions (auth, *arr style: Authentication: Forms)
# --------------------
class UserSession(Base):
    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String, unique=True, nullable=False, index=True)
    created_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False)


# --------------------
# Processing history (one row per worker attempt, per media file)
# --------------------
class JobHistory(Base):
    __tablename__ = "job_history"

    id = Column(Integer, primary_key=True, index=True)
    media_file_id = Column(Integer, ForeignKey("media_files.id"), nullable=False, index=True)
    file_name = Column(String, nullable=True)
    status = Column(String, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    verification_result = Column(Text, nullable=True)
    last_error = Column(Text, nullable=True)
    job_plan = Column(Text, nullable=True)
    size_original = Column(BigInteger, nullable=True)
    size_final = Column(BigInteger, nullable=True)
    output_path = Column(Text, nullable=True)


# --------------------
# Phase 2: worker agents and job dispatch
# --------------------
class Worker(Base):
    __tablename__ = "workers"

    id = Column(Integer, primary_key=True, index=True)
    worker_key = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=False)
    token_hash = Column(String, unique=True, nullable=False, index=True)
    version = Column(String, nullable=True)
    capabilities = Column(Text, nullable=True)  # JSON
    metrics = Column(Text, nullable=True)  # JSON: agent counters / last error
    status = Column(String, nullable=False, default="idle")
    last_seen = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    enabled = Column(Boolean, nullable=False, default=True)


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True, index=True)
    media_file_id = Column(Integer, ForeignKey("media_files.id"), nullable=False, index=True)
    worker_id = Column(Integer, ForeignKey("workers.id"), nullable=True, index=True)
    status = Column(String, nullable=False, default="queued")  # queued/leased/running/completed/failed/cancelled
    plan_json = Column(Text, nullable=True)
    result_json = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    attempt = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False)
    leased_at = Column(DateTime, nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
