"""
Inbound *arr webhook — the Rename event (phase 4: *arr -> Thresherr).

Radarr/Sonarr rename a file at import, or when the user runs a rename. The
file keeps its identity on disk (same device + inode) and only its path
changes. Thresherr's scanner already re-links such a file by identity, but only
when a scan happens to run. This module lets *arr announce the rename so the
row is re-linked at once, through an inbound webhook Thresherr exposes.

Safety contract (deliberate, do not relax):
- The endpoint authenticates with a secret token carried in the URL (Radarr
  and Sonarr do not send custom headers on a webhook); it is compared in
  constant time. A wrong token is a 401 and nothing else happens.
- It NEVER creates or deletes rows, NEVER touches a media file and NEVER
  writes to *arr. Only full_path/file_name of an EXISTING row are updated, and
  only after the new path is verified to exist on disk.
- It never guesses: a name matching 0 or more than one row is logged and
  skipped. A payload it does not understand changes nothing.
- A malformed payload cannot break it: every renamed item is handled in
  isolation and every failure is caught.
- Idempotent: a row already pointing at the new path is a no-op.
"""

import hmac
import os
import secrets

import models
from logging_setup import get_logger

logger = get_logger("arr_webhook")

TOKEN_KEY = "arr_webhook_token"
RENAME_EVENT = "Rename"
# Both *arr shapes: Radarr uses renamedMovieFiles, Sonarr renamedEpisodeFiles.
RENAME_KEYS = ("renamedMovieFiles", "renamedEpisodeFiles")


def get_webhook_token(db) -> str:
    """Current webhook token; auto-generated and persisted on first use."""
    row = (
        db.query(models.Setting)
        .filter(models.Setting.key == TOKEN_KEY)
        .first()
    )
    if row and row.value:
        return row.value
    token = secrets.token_urlsafe(32)
    db.add(models.Setting(key=TOKEN_KEY, value=token))
    db.commit()
    logger.info("arr webhook token generated (first run)")
    return token


def token_matches(db, provided) -> bool:
    """Constant-time check of a token against the stored one."""
    if not provided:
        return False
    expected = get_webhook_token(db)
    return hmac.compare_digest(str(provided).encode(), expected.encode())


def extract_renames(payload) -> list:
    """(previousPath, path) pairs from a Radarr or Sonarr Rename payload."""
    pairs = []
    if not isinstance(payload, dict):
        return pairs
    for key in RENAME_KEYS:
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            previous = item.get("previousPath")
            path = item.get("path")
            if previous and path:
                pairs.append((str(previous), str(path)))
    return pairs


def _find_row(db, previous_path: str, new_path: str):
    """The ONE row whose file_name matches; None when 0 or more than 1 match.

    Tries the announced previous name first, then the new name. Ambiguity
    (more than one row with the same name) is never resolved by guessing.
    """
    for candidate in (
        os.path.basename(previous_path),
        os.path.basename(new_path),
    ):
        if not candidate:
            continue
        rows = (
            db.query(models.MediaFile)
            .filter(models.MediaFile.file_name == candidate)
            .all()
        )
        if len(rows) == 1:
            return rows[0]
        if len(rows) > 1:
            return None
    return None


def _stat_signature(path: str):
    try:
        st = os.stat(path)
        return st.st_dev, st.st_ino, st.st_mtime
    except OSError:
        return None


def _find_by_identity(media):
    """The single path in the row's library whose (dev, ino) matches the row."""
    if media.disk_dev is None or media.disk_ino is None:
        return None
    library = media.library
    root = getattr(library, "media_path", None) if library else None
    if not root or not os.path.isdir(root):
        return None
    match = None
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_dev == media.disk_dev and st.st_ino == media.disk_ino:
                if match is not None:
                    return None  # more than one: never guess
                match = full
    return match


def _apply_relink(db, media, new_path: str) -> bool:
    """Point the row at new_path; identity survives, mtime is refreshed."""
    media.full_path = new_path
    media.file_name = os.path.basename(new_path)
    signature = _stat_signature(new_path)
    if signature is not None:
        media.observed_mtime = signature[2]
    db.commit()
    logger.info("arr rename: re-linked id=%s -> %s", media.id, new_path)
    return True


def _relink(db, media, previous_path: str, new_path: str) -> str:
    """Re-link one renamed row. Returns "" on success, else the skip reason."""
    current = media.full_path
    candidate = os.path.join(
        os.path.dirname(current), os.path.basename(new_path)
    )
    if os.path.normpath(candidate) == os.path.normpath(current):
        return "already points at the new path"  # idempotent no-op
    if os.path.exists(candidate):
        _apply_relink(db, media, candidate)
        return ""
    # The announced name is not where we expected: fall back to the file's
    # identity (dev+ino) anywhere in the row's library.
    found = _find_by_identity(media)
    if found:
        _apply_relink(db, media, found)
        return ""
    logger.warning(
        "arr rename: target missing for id=%s (%s -> %s); skipped",
        media.id, previous_path, new_path,
    )
    return "target file not found on disk"


def handle_rename(db, payload) -> dict:
    """Handle one *arr webhook payload. Returns a small result dict."""
    event = payload.get("eventType") if isinstance(payload, dict) else None
    if event != RENAME_EVENT:
        logger.debug("arr webhook ignored (eventType=%s)", event)
        return {"ok": True, "relinked": 0, "skipped": 0}
    pairs = extract_renames(payload)
    if not pairs:
        logger.debug("arr rename webhook with no renamed files; ignored")
        return {"ok": True, "relinked": 0, "skipped": 0}

    relinked = 0
    skipped = 0
    skipped_details = []
    for previous_path, new_path in pairs:
        name = os.path.basename(new_path) or os.path.basename(previous_path)
        try:
            media = _find_row(db, previous_path, new_path)
            if media is None:
                logger.warning(
                    "arr rename: no unique row for %s -> %s; skipped",
                    previous_path, new_path,
                )
                skipped += 1
                skipped_details.append(f"{name} (no unique row)")
                continue
            reason = _relink(db, media, previous_path, new_path)
            if reason:
                skipped += 1
                skipped_details.append(f"{name} ({reason})")
            else:
                relinked += 1
        except Exception:
            db.rollback()
            logger.exception(
                "arr rename: failed for %s -> %s", previous_path, new_path
            )
            skipped += 1
            skipped_details.append(f"{name} (error)")

    logger.info(
        "arr rename webhook: %s re-linked, %s skipped%s",
        relinked,
        skipped,
        ("; skipped: " + ", ".join(skipped_details)) if skipped_details else "",
    )
    return {"ok": True, "relinked": relinked, "skipped": skipped}
