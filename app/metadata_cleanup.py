"""eMuwarr-style track naming and metadata cleanup helpers (pure)."""
from __future__ import annotations

import re

_LANG_NAMES = {
    "spa": "Español (Castellano)", "esp": "Español (Castellano)", "es": "Español (Castellano)",
    "latam": "Español (Latinoamérica)", "es-419": "Español (Latinoamérica)",
    "eng": "Inglés", "en": "Inglés", "fra": "Francés", "fre": "Francés",
    "deu": "Alemán", "ger": "Alemán", "ita": "Italiano", "por": "Portugués",
    "jpn": "Japonés", "kor": "Coreano", "rus": "Ruso", "chi": "Chino", "zho": "Chino",
    "cat": "Català", "eus": "Euskera", "baq": "Euskera", "glg": "Gallego",
    "und": "Desconocido",
}
_LANG_MKV = {
    "esp": "spa", "es": "spa", "latam": "spa", "es-419": "spa",
    "en": "eng", "fr": "fra", "fre": "fra", "ger": "deu", "de": "deu",
    "it": "ita", "pt": "por", "ja": "jpn", "ko": "kor", "ru": "rus",
    "zh": "chi", "zho": "chi", "eu": "eus", "baq": "eus", "gl": "glg",
}

_FORCED_RE = re.compile(r"for[cz]|forced", re.IGNORECASE)
_SDH_RE = re.compile(r"\b(?:sdh|hi|hearing[ _-]?impaired)\b", re.IGNORECASE)
_COMMENTARY_RE = re.compile(r"commentary|comentario|comentarios", re.IGNORECASE)
_AUDIODESC_RE = re.compile(r"audio[ _-]?desc|audiodesc|descripci[oó]n de audio", re.IGNORECASE)


def language_name(code):
    c = (code or "und").strip().lower()
    return _LANG_NAMES.get(c, c.upper() if c else "Desconocido")


def mkv_language_code(lang):
    c = (lang or "").strip().lower()
    if not c or c == "und":
        return "und"
    return _LANG_MKV.get(c, c)


def audio_codec_label(codec):
    text = (codec or "").lower()
    if "truehd" in text:
        return "TrueHD"
    if "mlp" in text:
        return "MLP"
    if "dts-hd" in text or "dtshd" in text:
        return "DTS-HD"
    if "dts" in text:
        return "DTS"
    if "eac3" in text or "e-ac-3" in text:
        return "DD+"
    if "ac3" in text or "ac-3" in text:
        return "DD"
    if "aac" in text:
        return "AAC"
    if "flac" in text:
        return "FLAC"
    if "opus" in text:
        return "Opus"
    if "mp3" in text:
        return "MP3"
    if "pcm" in text:
        return "PCM"
    return (codec or "").strip().upper() or "?"


def video_codec_label(codec):
    text = (codec or "").lower()
    if "hevc" in text or "h265" in text or "h.265" in text:
        return "HEVC"
    if "h264" in text or "avc" in text or "h.264" in text:
        return "AVC"
    if "av1" in text:
        return "AV1"
    if "vp9" in text:
        return "VP9"
    return (codec or "").strip().upper() or "?"


def format_channels(channels):
    try:
        n = int(channels)
    except (TypeError, ValueError):
        return ""
    return {1: "1.0", 2: "2.0", 3: "2.1", 4: "4.0", 6: "5.1", 8: "7.1"}.get(n, f"{n}ch")


def audio_title(language, codec, channels=None, title=None):
    qualifiers = []
    if _COMMENTARY_RE.search(title or ""):
        qualifiers.append("Comentarios")
    if _AUDIODESC_RE.search(title or ""):
        qualifiers.append("Audiodescripción")
    rest = " ".join(x for x in (audio_codec_label(codec), format_channels(channels)) if x)
    parts = [language_name(language)]
    if rest:
        parts.append(rest)
    parts.extend(qualifiers)
    return " - ".join(parts)


def subtitle_title(language, forced=False, title=None, hearing_impaired=False):
    qualifiers = []
    if forced or _FORCED_RE.search(title or ""):
        qualifiers.append("Forzado")
    if hearing_impaired or _SDH_RE.search(title or ""):
        qualifiers.append("SDH")
    if _COMMENTARY_RE.search(title or ""):
        qualifiers.append("Comentarios")
    return " - ".join([language_name(language)] + qualifiers)
