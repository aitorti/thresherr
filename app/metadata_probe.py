"""Pure ffprobe metadata helpers (no DB / no app imports).

Shared by the scanner, the orchestrator and the HTTP worker agent.
"""
import json
import logging
import re
import subprocess
import unicodedata

import naming
import spam_detect

logger = logging.getLogger("thresherr.metadata")

SUMMARY_FIELDS = (
    "video_codec",
    "resolution",
    "video_bitrate",
    "audio_codec",
    "audio_languages",
    "subtitle_codec",
    "subtitle_languages",
)

SUMMARY_VERSION = 4


def clean_stream_title(title: str) -> str:
    """
    Remove spam signatures (URLs, sites, handles, credits) from a stream title
    for language inference only. Parenthesised qualifiers such as
    "(Latin America)", "(Latino)" or "(Castellano)" are kept: they are what
    distinguishes latam from spa.
    """
    if not title:
        return ""
    return spam_detect.remove_spam(title).strip().lower()


def _normalize_text(value: str) -> str:
    """
    Normalize text for robust keyword matching:
    - Lowercase
    - Remove accents (NFKD)
    - Collapse whitespace
    """
    if not value:
        return ""
    value = value.strip().lower()
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = re.sub(r"\s+", " ", value)
    return value


def _is_unknown_language(lang: str) -> bool:
    """
    Returns True if a language tag is missing or effectively 'undetermined'.
    """
    if not lang:
        return True
    lang = lang.strip().lower()
    return lang in {"und", "undetermined", "unknown", "undefined", "none", "null", "-"}


def _map_to_iso639_2(lang: str) -> str:
    """
    Normalize common 2-letter codes to ISO-639-2 (3-letter) when possible.
    Keeps unknown values unchanged.
    """
    if not lang:
        return "und"
    lang = lang.strip().lower()

    # Common 2-letter → 3-letter mappings (extend as needed)
    mapping = {
        "en": "eng",
        "es": "spa",
        "esp": "spa",
        "fr": "fra",
        "it": "ita",
        "de": "deu",
        "pt": "por",
        "ja": "jpn",
        "zh": "chi",
        "ru": "rus",
        "nl": "nld",
    }
    return mapping.get(lang, lang)


def infer_stream_language(tags: dict) -> str:
    """
    Infer a canonical language code for a stream using:
    1) tags.language (primary)
    2) tags.title (fallback if language is missing/und)

    Special handling:
    - Distinguish 'spa' vs 'latam' using LATAM keywords (title-based).
    """
    
    # Normalize tag keys to lowercase (ffprobe may return LANGUAGE, TITLE, etc.)
    tags = {k.lower(): v for k, v in tags.items()}

    raw_lang = (tags.get("language") or "")
    raw_title = (tags.get("title") or "")

    lang = _map_to_iso639_2(_normalize_text(raw_lang))
    title = _normalize_text(clean_stream_title(raw_title))

    # Keywords that indicate Latin American Spanish variants
    latam_keywords = {
        "latam", "latino", "latin", "latin american", "latin america",
        "latinoamerica", "latinoamericano", "latino america", "es-419", "es_419",
        "america", "americano", "mexico", "argentina", "colombia", "chile",
        "peru", "venezuela", "ecuador", "uruguay", "paraguay", "bolivia",
    }

    # If language is known and Spanish-like, apply spa/latam refinement
    if not _is_unknown_language(lang):
        if lang in {"spa", "es", "esp"}:
            return "latam" if any(k in title for k in latam_keywords) else "spa"
        return lang

    # Fallback: infer from title keywords
    # Keep this small and opinionated; extend based on your library
    title_map = {
        "spa": ["castellano", "espanol", "español", "spanish"],
        "eng": ["ingles", "inglés", "english", "eng", "vo", "original"],
        "fra": ["frances", "français", "french", "vff", "vfq"],
        "ita": ["italiano", "italian"],
        "deu": ["aleman", "alemán", "german", "deutsch"],
        "por": ["portugues", "portugués", "portuguese", "por"],
    }

    inferred = "und"
    for iso, keywords in title_map.items():
        if any(k in title for k in keywords):
            inferred = iso
            break

    if inferred == "spa":
        return "latam" if any(k in title for k in latam_keywords) else "spa"

    return inferred


def _classify_subtitle_type(tags: dict, disp: dict) -> str:
    """Classify a subtitle track as full / forced / sdh / cc (flags win)."""
    if disp.get("forced"):
        return "forced"
    if disp.get("hearing_impaired"):
        return "sdh"
    if disp.get("captions"):
        return "cc"
    lowered = {str(k).lower(): v for k, v in (tags or {}).items()}
    title = str(lowered.get("title") or "").lower()
    if re.search(r"forced|\bforzad[oa]s?\b", title):
        return "forced"
    if re.search(r"\b(sdh|hearing\s*impaired|for the deaf|deaf\s*subtitle)\b", title):
        return "sdh"
    if re.search(r"\b(closed\s*captions?|\bcc\b)", title):
        return "cc"
    return "full"


def get_video_metadata(file_path: str) -> dict:
    """
    Uses ffprobe to extract *summary* metadata for UI.
    This data MUST NOT be trusted by the worker.
    """

    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
        file_path,
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
        )

        data = json.loads(result.stdout)
        spam_findings = spam_detect.find_metadata_spam(data)

        video_codec = None
        resolution = None
        video_bitrate = None
        audio_codecs = set()
        audio_languages = []
        subtitle_codecs = set()
        subtitle_languages = []
        subtitle_types = []

        for stream in data.get("streams", []):
            stype = stream.get("codec_type")
            codec = stream.get("codec_name", "unknown")
            tags = stream.get("tags") or {}

            if stype == "video" and not video_codec:
                video_codec = codec
                try:
                    video_bitrate = int(stream["bit_rate"])
                except (KeyError, TypeError, ValueError):
                    video_bitrate = None
                # Commercial tier from BOTH dimensions (letterbox-safe):
                # a 1920x800 scope release is 1080p, not 720p.
                resolution = naming.quality_from_dimensions(
                    stream.get("width"), stream.get("height")
                )

            elif stype == "audio":
                audio_codecs.add(codec)
                lang = infer_stream_language(tags)
                if lang not in audio_languages:
                    audio_languages.append(lang)

            elif stype == "subtitle":
                subtitle_codecs.add(codec)
                lang = infer_stream_language(tags)
                if lang not in subtitle_languages:
                    subtitle_languages.append(lang)
                sub_type = _classify_subtitle_type(tags, stream.get("disposition") or {})
                if sub_type not in subtitle_types:
                    subtitle_types.append(sub_type)

        return {
            "video_codec": video_codec,
            "resolution": resolution,
            "video_bitrate": video_bitrate,
            "audio_codec": ", ".join(sorted(audio_codecs)) if audio_codecs else None,
            "audio_languages": ", ".join(audio_languages) if audio_languages else None,
            "subtitle_codec": ", ".join(sorted(subtitle_codecs)) if subtitle_codecs else None,
            "subtitle_languages": ", ".join(subtitle_languages) if subtitle_languages else None,
            "subtitle_types": ", ".join(subtitle_types) if subtitle_types else None,
            "metadata_spam": json.dumps(spam_findings, ensure_ascii=False) if spam_findings else None,
        }

    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", file_path, exc)
        return {
            "video_codec": None,
            "resolution": None,
            "video_bitrate": None,
            "audio_codec": None,
            "audio_languages": None,
            "subtitle_codec": None,
            "subtitle_languages": None,
        }
