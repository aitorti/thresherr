"""
Tell *arr the truth about the files Thresherr changed.

*arr keeps, per file, a quality label (source + resolution) that drives its
upgrade decisions. When Thresherr changes a file — it downscales it, or the
name came in lying — that label goes stale and *arr starts chasing something
it already has. This module tells *arr what the file really is, through *arr's
own API and in *arr's own vocabulary: the SOURCE stays exactly as *arr has it,
the RESOLUTION is the measured one.

Safety contract (deliberate, do not relax):
- It only ever rewrites the quality field of *arr's own record for a file.
- It NEVER deletes anything, never touches media files, never writes
  Thresherr's sizes or any other column.
- A file whose target quality does not exist in *arr's ladder is reported and
  left alone. Nothing is guessed.
- Every *arr failure is caught: a broken integration never breaks a scan.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

import models

TIMEOUT = 20
PAUSE = 0.15  # between writes, be a good neighbour
RESOLUTION_RE = re.compile(r"(?<!\d)(2160p|1440p|1080p|720p|576p|480p)(?!\d)")
EPISODE_RE = re.compile(r"(?i)S\d+E\d+")
ARR_KINDS = ("radarr", "sonarr")

# Set this in an environment that must never write to *arr (read-only environments): the
# preview keeps working, the sync refuses. A test database describes test
# files, and pairing them against the real *arr would write test values there.
READ_ONLY_ENV = "THRESHERR_ARR_READ_ONLY"


def read_only() -> bool:
    """True when this instance must never write to *arr."""
    return (os.environ.get(READ_ONLY_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


class ArrError(Exception):
    """Anything that went wrong talking to *arr."""


class ArrClient:
    """Minimal Radarr/Sonarr API client: reads, and the one write we need."""

    def __init__(self, base_url: str, api_key: str, timeout: int = TIMEOUT):
        self.base_url = (base_url or "").rstrip("/")
        self._key = api_key or ""
        self.timeout = timeout

    def _request(self, path: str, method: str = "GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base_url + path, method=method, data=data,
            headers={"X-Api-Key": self._key, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode()
        except urllib.error.HTTPError as exc:
            raise ArrError("HTTP %s en %s" % (exc.code, path))
        except OSError as exc:
            raise ArrError("no se pudo conectar con %s (%s)" % (self.base_url, exc))
        return json.loads(raw) if raw else None

    # ---- reads ----------------------------------------------------------
    def status(self) -> dict:
        return self._request("/api/v3/system/status")

    def qualities(self) -> dict:
        """name -> {id, weight} for every quality this instance knows."""
        out = {}
        for item in self._request("/api/v3/qualitydefinition"):
            quality = item.get("quality") or {}
            name = item.get("title") or quality.get("name")
            if name and quality.get("id") is not None:
                out[name] = {"id": quality["id"], "weight": item.get("weight") or 0}
        return out

    def cutoffs(self) -> dict:
        """profile id -> cutoff quality name."""
        out = {}
        for profile in self._request("/api/v3/qualityprofile"):
            out[profile.get("id")] = profile.get("cutoff")
        return out

    def movie_index(self) -> dict:
        """Radarr: movie folder -> the record of its file."""
        index = {}
        for movie in self._request("/api/v3/movie"):
            movie_file = movie.get("movieFile")
            if not movie_file:
                continue
            folder = os.path.basename((movie.get("path") or "").rstrip("/"))
            quality = (movie_file.get("quality") or {}).get("quality") or {}
            index[folder] = {
                "file_id": movie_file.get("id"),
                "quality_name": quality.get("name"),
                "profile_id": movie.get("qualityProfileId"),
            }
        return index

    def series_index(self) -> dict:
        """Sonarr: (series folder, SxxExx) -> the record of that episode file."""
        index = {}
        for series in self._request("/api/v3/series"):
            folder = os.path.basename((series.get("path") or "").rstrip("/"))
            files = self._request("/api/v3/episodefile?seriesId=%s" % series.get("id")) or []
            for episode_file in files:
                name = os.path.basename(episode_file.get("relativePath") or "")
                match = EPISODE_RE.search(name)
                if not match:
                    continue
                quality = (episode_file.get("quality") or {}).get("quality") or {}
                index[(folder, match.group(0).upper())] = {
                    "file_id": episode_file.get("id"),
                    "quality_name": quality.get("name"),
                    "profile_id": series.get("qualityProfileId"),
                }
        return index

    # ---- the single write ------------------------------------------------
    def set_quality(self, file_id, quality_id) -> None:
        path = "/api/v3/moviefile/%s" % file_id
        resource = self._request(path)
        resource.setdefault("quality", {}).setdefault("quality", {})["id"] = quality_id
        self._request(path, method="PUT", body=resource)


# ---- configuration ---------------------------------------------------------

def instances(db) -> list:
    """[(connection_id, kind, url, api_key)] for the enabled *arr connections."""
    out = []
    for connection in db.query(models.Connection).filter(
        models.Connection.kind.in_(ARR_KINDS)
    ).all():
        if not connection.enabled:
            continue
        try:
            config = json.loads(connection.config or "{}")
        except ValueError:
            continue
        url = (config.get("url") or "").strip()
        key = (config.get("api_key") or "").strip()
        if url and key:
            out.append((connection.id, connection.kind, url, key))
    return out


def test_connection(url: str, api_key: str) -> str:
    """Human-readable result of talking to an instance (used by the UI)."""
    try:
        info = ArrClient(url, api_key).status()
    except ArrError as exc:
        return "ERROR: %s" % exc
    return "OK: %s %s" % (info.get("appName") or "?", info.get("version") or "")


def match_key(kind: str, library, full_path: str, file_name: str):
    """What identifies this file inside its *arr instance."""
    media_path = (library.media_path or "").rstrip("/")
    relative = full_path[len(media_path):].lstrip("/") if full_path.startswith(media_path) else ""
    parts = [part for part in relative.split("/") if part]
    if kind == "radarr":
        # <movies root>/<Movie folder>/<file>
        return parts[0] if parts else None
    # Sonarr: the library IS the series folder; the episode code lives in the name
    match = EPISODE_RE.search(file_name or "")
    return (os.path.basename(media_path), match.group(0).upper() if match else None)


def _measured_resolution(media) -> str:
    return (media.resolution or "").strip().lower()


# ---- the plan and the sync -------------------------------------------------

def build_plan(db) -> dict:
    """
    What we would tell *arr, without telling it yet.

    Returns {"items": [...], "libraries": n, "unmapped": n, "errors": [...]}. 
    Read-only, both sides.
    """
    items = []
    errors = []
    unmapped = 0
    compared = []
    skipped_libraries = []
    clients = {}
    for connection_id, kind, url, key in instances(db):
        clients[connection_id] = (kind, ArrClient(url, key))

    for library in db.query(models.Library).all():
        pairing = clients.get(library.arr_instance_id)
        if not pairing:
            skipped_libraries.append(library.name)
            continue
        compared.append(library.name)
        kind, client = pairing
        try:
            ladder = client.qualities()
            cutoffs = client.cutoffs()
            index = client.movie_index() if kind == "radarr" else client.series_index()
            # The API gives the cutoff as a quality id; the ladder gives us the
            # name and the weight we compare against.
            by_id = {entry["id"]: (name, entry.get("weight") or 0)
                     for name, entry in ladder.items()}
        except ArrError as exc:
            errors.append("%s: %s" % (library.name, exc))
            continue
        for media in db.query(models.MediaFile).filter(
            models.MediaFile.library_id == library.id
        ).all():
            key = match_key(kind, library, media.full_path, media.file_name)
            record = index.get(key)
            if not record:
                unmapped += 1
                continue
            current = record.get("quality_name")
            measured = _measured_resolution(media)
            if not current or not measured:
                continue
            match = RESOLUTION_RE.search(current)
            if not match:
                continue  # no resolution in the label (SDTV/DVD): nothing to compare
            if match.group(1).lower() == measured:
                continue  # already the truth
            target = current[:match.start(1)] + measured + current[match.end(1):]
            entry = ladder.get(target)
            cutoff_name, cutoff_weight = by_id.get(
                cutoffs.get(record.get("profile_id")), (None, None)
            )
            item = {
                "library": library.name,
                "media_id": media.id,
                "file_name": media.file_name,
                "file_id": record.get("file_id"),
                "current": current,
                "target": target,
                "quality_id": entry["id"] if entry else None,
                "expressible": entry is not None,
                # Only a known cutoff can warn: an unknown one must not pretend
                # the file is fine, and must not pretend it is not either.
                "meets_cutoff": (
                    None if (entry is None or cutoff_weight is None)
                    else entry.get("weight", 0) >= cutoff_weight
                ),
                "cutoff": cutoff_name,
            }
            items.append(item)
    return {"items": items, "unmapped": unmapped, "errors": errors,
            "compared": compared, "skipped": skipped_libraries}


def apply_plan(db, plan: dict) -> dict:
    """Send the corrections to *arr. Only rewrites the quality field."""
    if read_only():
        logger_note = ("solo lectura: esta instancia no escribe en *arr "
                       "(%s=1)" % READ_ONLY_ENV)
        return {"applied": 0, "failed": 0,
                "skipped": len(plan.get("items") or []),
                "problems": [logger_note], "read_only": True}
    clients = {}
    for connection_id, kind, url, key in instances(db):
        clients[connection_id] = ArrClient(url, key)
    by_library = {
        library.name: library for library in db.query(models.Library).all()
    }
    applied = failed = skipped = 0
    problems = []
    for item in plan.get("items") or []:
        if not item.get("expressible"):
            skipped += 1
            continue
        library = by_library.get(item["library"])
        pairing = clients.get(library.arr_instance_id) if library else None
        if pairing is None:
            skipped += 1
            continue
        try:
            pairing.set_quality(item["file_id"], item["quality_id"])
        except ArrError as exc:
            failed += 1
            problems.append("%s: %s" % (item["library"], exc))
            continue
        applied += 1
        time.sleep(PAUSE)
    return {"applied": applied, "failed": failed, "skipped": skipped, "problems": problems}


def sync(db, dry_run: bool = False) -> dict:
    """Build the plan (and apply it unless dry_run). Never deletes anything."""
    plan = build_plan(db)
    out = {
        "planned": len(plan["items"]),
        "not_expressible": sum(1 for i in plan["items"] if not i["expressible"]),
        "unmapped": plan["unmapped"],
        "compared": plan.get("compared") or [],
        "skipped": plan.get("skipped") or [],
        "errors": plan["errors"],
        "applied": 0,
        "failed": 0,
        "skipped": 0,
        "problems": [],
        "read_only": read_only(),
    }
    if dry_run:
        return out
    result = apply_plan(db, plan)
    out.update(result)
    return out


# ---- configuration helpers (used by the settings screen) -------------------

def _config_of(connection) -> dict:
    try:
        config = json.loads((connection.config if connection else "") or "{}")
    except ValueError:
        config = {}
    return config if isinstance(config, dict) else {}


def connection_for(db, kind: str, create: bool = False):
    """The single connections row for a kind (created on demand)."""
    connection = (
        db.query(models.Connection)
        .filter(models.Connection.kind == kind)
        .first()
    )
    if connection is None and create:
        connection = models.Connection(
            name=kind.capitalize(), kind=kind, enabled=False, config="{}"
        )
        db.add(connection)
        db.commit()
    return connection


def instances_context(db) -> list:
    """What the settings screen needs to render one block per kind."""
    out = []
    for kind in ARR_KINDS:
        connection = connection_for(db, kind)
        config = _config_of(connection)
        assigned = 0
        if connection is not None:
            assigned = (
                db.query(models.Library)
                .filter(models.Library.arr_instance_id == connection.id)
                .count()
            )
        out.append({
            "kind": kind,
            "label": kind.capitalize(),
            "enabled": bool(connection and connection.enabled),
            "url": (config.get("url") or "").strip(),
            "has_key": bool((config.get("api_key") or "").strip()),
            "connection_id": connection.id if connection else None,
            "libraries_assigned": assigned,
        })
    return out


def save_instances(db, form) -> None:
    """Save the two instance forms and the per-library pairing.

    An empty API key field means "keep the stored one": the value is never
    sent back to the browser, so it can never be read from the page.
    """
    for kind in ARR_KINDS:
        connection = connection_for(db, kind, create=True)
        config = _config_of(connection)
        submitted_key = (form.get("%s_key" % kind) or "").strip()
        connection.enabled = bool(form.get("%s_enabled" % kind))
        connection.config = json.dumps({
            "url": (form.get("%s_url" % kind) or "").strip(),
            "api_key": submitted_key or (config.get("api_key") or ""),
        })
    for library in db.query(models.Library).all():
        value = form.get("arr_instance_%s" % library.id)
        library.arr_instance_id = int(value) if value else None
    db.commit()


def describe_connection(db, kind: str) -> str:
    """Human answer to "is this instance reachable?" (settings screen)."""
    connection = connection_for(db, kind)
    config = _config_of(connection)
    url = (config.get("url") or "").strip()
    key = (config.get("api_key") or "").strip()
    if not url or not key:
        return "%s: %s" % (kind.capitalize(), "sin URL o sin API key")
    return "%s: %s" % (kind.capitalize(), test_connection(url, key))


def library_rows(db) -> list:
    """Libraries for the pairing table of the settings screen."""
    return [
        {"id": library.id, "name": library.name,
         "arr_instance_id": library.arr_instance_id}
        for library in db.query(models.Library).order_by(models.Library.name).all()
    ]
