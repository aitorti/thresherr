"""
Thresherr file naming. There are TWO models, decided per library:

- "*arr" mode (the library has an *arr instance assigned): *arr owns the name.
  Thresherr never invents or reformats it; it takes the name it finds and, when
  the resolution or the language token disagrees with what the file MEASURES,
  rewrites that token alone (WEBDL-1080p -> WEBDL-720p, ES-EN -> ES+EN).
- "template" mode (no *arr instance): Thresherr builds the whole name from the
  user's template (build_output_name) with the MEASURED values, in Thresherr's
  own vocabulary: the raw codec families ("h264", "eac3"), the measured
  resolution tier and *arr's "+" separator for languages. The release source is
  never invented (no WEBDL/Bluray). A library with no *arr has no other namer.

The codec/language label helpers below translate the raw values for the *arr
display surface; the transcoder always works with the raw ffprobe values.

Pure module: no database, no worker imports — easy to unit test.
"""

import os
import re

# Tokens the naming template understands (Radarr-style), used by template mode.
KNOWN_TOKENS = {
    "Title",
    "Year",
    "Quality",
    "VideoCodec",
    "AudioCodec",
    "AudioLanguages",
    "SubtitleLanguages",
    "Container",
}

# ISO 639-2 -> ISO 639-1 for compact, Radarr-like names (ES-EN instead of SPA-ENG)
_LANG_SHORT = {
    "spa": "es", "eng": "en", "fra": "fr", "deu": "de", "ita": "it",
    "por": "pt", "jpn": "ja", "chi": "zh", "zho": "zh", "rus": "ru",
    "nld": "nl", "cat": "ca", "eus": "eu", "baq": "eu", "glg": "gl",
    "pol": "pl", "swe": "sv", "nor": "no", "dan": "da", "fin": "fi",
    "tur": "tr", "ara": "ar", "hin": "hi", "kor": "ko", "tha": "th",
    "vie": "vi", "ces": "cs", "ell": "el", "hun": "hu", "ron": "ro",
    "ukr": "uk", "heb": "he", "lat": "la",
}

_YEAR_RE = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")
_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_NAME_LENGTH = 180

# Release-name noise removed from titles (source, resolution, codecs...)
_RELEASE_NOISE_RE = re.compile(
    r"(?i)\b(?:"
    r"hdtv|hdtvrip|pdtv|sdtv|dvdrip|bdrip|brrip|bluray|blu-ray|webrip|web-dl|webdl|"
    r"hdr10|hdr|dv|dovi|uhd|x264|x265|h264|h265|hevc|avc|av1|vp9|mpeg4|mpeg-4|divx|xvid|"
    r"aac|ac3|eac3|dts|truehd|flac|mp3|atmos|multi|proper|repack|remux|extended|remastered|"
    r"\d{3,4}p"
    r")\b\.?"
)


def short_language(lang: str | None) -> str | None:
    """spa -> ES, eng -> EN; unknown codes uppercased as-is; und -> None."""
    if not lang:
        return None
    lang = lang.strip().lower()
    if lang == "und":
        return None
    return _LANG_SHORT.get(lang, lang).upper()


# *arr video codec vocabulary (Radarr/Sonarr MediaInfoFormatter): ffprobe
# reports the codec FAMILY ("h264", "hevc") while *arr labels it the way users
# and scene names call it ("x264", "x265"). We map deterministically and do NOT
# consult the release name the way *arr does, so the label never depends on how
# the file happens to be called.
_VIDEO_CODEC_LABELS = {
    "h264": "x264",
    "avc": "x264",
    "hevc": "x265",
    "h265": "x265",
    "mpeg2video": "MPEG2",
    "mpeg1video": "MPEG",
    "mpeg4": "MPEG4",
    "vc1": "VC1",
    "vc1image": "VC1",
    "av1": "AV1",
    "vp6": "VP6", "vp6a": "VP6", "vp6f": "VP6",
    "vp7": "VP7", "vp8": "VP8", "vp9": "VP9",
    "wmv1": "WMV", "wmv2": "WMV", "wmv3": "WMV", "wmv3image": "WMV",
    "mjpeg": "MJPEG",
}


def short_video_codec(codec: str | None) -> str | None:
    """ffprobe codec -> *arr style label: h264 -> x264, hevc -> x265.

    Unknown codecs are uppercased as-is (never invented, never dropped), the
    same convention as short_language(). The XviD/DivX distinction *arr makes
    needs the AVI codec tag, which the summary does not carry, so MPEG-4 Part 2
    keeps its own name instead of guessing a brand.
    """
    if not codec:
        return None
    key = codec.strip().lower()
    if key in _VIDEO_CODEC_LABELS:
        return _VIDEO_CODEC_LABELS[key]
    if key.startswith("msmpeg4"):
        return "MPEG4"
    return codec.strip().upper()


# *arr audio codec vocabulary (Radarr/Sonarr MediaInfoFormatter). Same idea as
# the video labels: ffprobe says "eac3", *arr says "EAC3". The DTS flavour
# (DTS-HD MA, DTS:X) is decided by the stream profile, which the media summary
# does not carry, so plain "dts" stays "DTS" instead of guessing.
_AUDIO_CODEC_LABELS = {
    "truehd": "TrueHD",
    "flac": "FLAC",
    "dts": "DTS",
    "eac3": "EAC3",
    "ac3": "AC3",
    "aac": "AAC",
    "aac_latm": "AAC",
    "mp3": "MP3",
    "mp2": "MP2",
    "opus": "Opus",
    "vorbis": "Vorbis",
    "wmav1": "WMA",
    "wmav2": "WMA",
    "wmapro": "WMA",
}


def short_audio_codec(codec: str | None) -> str | None:
    """ffprobe audio codec -> *arr style label: eac3 -> EAC3, ac3 -> AC3.

    Uncompressed streams collapse to PCM and unknown codecs are uppercased
    as-is, the same convention as short_language()/short_video_codec().
    """
    if not codec:
        return None
    key = codec.strip().lower()
    if key in _AUDIO_CODEC_LABELS:
        return _AUDIO_CODEC_LABELS[key]
    if key.startswith("pcm_") or key.startswith("adpcm_"):
        return "PCM"
    return codec.strip().upper()


def extract_year(title: str) -> str:
    """First 19xx/20xx year found in the original title, if any."""
    match = _YEAR_RE.search(title or "")
    return match.group(0) if match else ""


def clean_title(file_name: str) -> str:
    """
    Extract a clean movie title from a release file name.

    '300 (2007) HDTV-1080p.mkv'                -> '300'
    'The Dark Knight 2008 1080p BluRay x264.mkv' -> 'The Dark Knight'
    'Underworld - Rise of the Lycans (2009).mkv' -> 'Underworld - Rise of the Lycans'

    The year is removed so the {Year} token is the single source of truth
    (no duplicated info). Falls back to the raw name when nothing is left.
    """
    raw = os.path.splitext(os.path.basename(file_name or ""))[0]

    name = re.sub(r"[._]", " ", raw)
    name = _YEAR_RE.sub(" ", name)
    name = name.replace("(", " ").replace(")", " ")
    # Bracketed blocks are release noise (thresherr's own [Quality Codec
    # Langs] or group tags) — drop them entirely.
    name = re.sub(r"\[[^\]]*\]", " ", name)
    name = _RELEASE_NOISE_RE.sub(" ", name)
    # Normalize separator dashes, but keep word-internal hyphens intact
    # (Spider-Man, X-Men -> not "Spider - Man"). A dash is a separator
    # only when it is NOT flanked by word characters on both sides.
    name = re.sub(r"(?<!\w)[-–](?!\w)", " - ", name)
    name = re.sub(r"\s+", " ", name).strip(" -")

    if not name:
        # e.g. '1984 (1984)' -> everything removed; keep the raw name
        return re.sub(r"[._]", " ", raw).strip()
    return name


# Resolution tiers, in pixels. Each threshold sits a few percent BELOW the
# nominal resolution on purpose: real releases are cropped, anamorphic or
# letterboxed, so a 1080p master often measures 1918x800 or 1914x1038. With the
# exact nominal values those fell a whole tier (a 1914x1038 file was reported as
# 720p). Width OR height decides, so a scope release (1920x800) and a 4:3
# master (1454x1080) still land on the right tier.
_RESOLUTION_TIERS = (
    ("2160p", 3800, 2000),  # nominal 3840x2160
    ("1440p", 2500, 1400),  # nominal 2560x1440
    ("1080p", 1900, 1000),  # nominal 1920x1080
    ("720p", 1200, 700),    # nominal 1280x720
    ("480p", 700, 480),     # nominal 720x576 / 854x480
)


def quality_from_dimensions(width: int | None, height: int | None) -> str | None:
    """
    Commercial resolution tier from stream dimensions.

    Uses BOTH width and height so letterboxed scope releases (1920x800,
    which are sold as 1080p) and 4:3 masters (1440x1080, sold as 1080p)
    map to the right tier instead of the raw pixel height. The thresholds sit
    slightly below the nominal resolution so real-world crops are not demoted
    a whole tier.
    """
    if not width and not height:
        return None
    w = width or 0
    h = height or 0
    for label, min_width, min_height in _RESOLUTION_TIERS:
        if w >= min_width or h >= min_height:
            return label
    return f"{h}p" if h else None


# A token that renders empty leaves its brackets behind ("The Bear () ").
# Only matching pairs go: "[)" is release noise, not an empty group.
_EMPTY_GROUPS_RE = re.compile(r"\(\s*\)|\[\s*\]")

# Two or more separators in a row, with or without spaces (" - - ", "--").
_SEPARATOR_RUN_RE = re.compile(r"(\s*)([-_.])(?:\s*[-_.])+(\s*)")


def _squeeze_separator_run(match) -> str:
    """Keep one separator for a whole run, spaced only if the run had spaces."""
    separator = match.group(2)
    spaced = any(ch.isspace() for ch in match.group(0))
    return f" {separator} " if spaced else separator


def _collapse(text: str) -> str:
    """Clean up separators left behind by empty tokens.

    An empty token leaves its brackets behind ("The Bear () [1080p x264]"),
    so empty groups are dropped and the separators they expose are squeezed.
    It loops until the text stops changing, so nested cases resolve too
    ("[()]" -> ""). Word-internal hyphens are never touched
    ("X-Men - First Class" is left as is).
    """
    for _ in range(10):
        before = text
        # Empty bracket groups: "()" "( )" "[]" "[ ]" (not "[)").
        text = _EMPTY_GROUPS_RE.sub("", text)
        text = re.sub(r"\s+([\]\)])", r"\1", text)
        text = re.sub(r"([\[\(])\s+", r"\1", text)
        text = re.sub(r"\s{2,}", " ", text)
        # A separator run with spaces between (" - - " -> " -").
        text = _SEPARATOR_RUN_RE.sub(_squeeze_separator_run, text)
        text = re.sub(r"([ _.\-])\1+", r"\1", text)
        # Collapse spacing around underscore/dot separators only; dashes keep
        # their spacing so hyphenated titles stay "X-Men - First Class".
        text = re.sub(r"\s*([_.])\s*", r"\1", text)
        if text == before:
            break
    return text.strip(" _.-")


def sanitize_name(name: str) -> str:
    """Strip filesystem-invalid characters and trim for safety."""
    name = _INVALID_FS_CHARS.sub("_", name)
    name = name.strip().rstrip(".")
    if not name:
        return ""
    return name[:_MAX_NAME_LENGTH].rstrip(" _.-")


def build_output_name(
    *,
    template: str,
    title: str,
    year: str = "",
    quality: str = "",
    video_codec: str = "",
    audio_codecs: str = "",
    audio_languages: str = "",
    subtitle_languages: str = "",
    container: str = "mkv",
) -> str | None:
    """
    Render the naming template into a full file name (with extension).

    Template mode only. Returns None when the template is empty or produces an
    empty name (callers then keep the original file name).
    """
    if not template or not template.strip():
        return None

    values = {
        "Title": title,
        "Year": year,
        "Quality": quality,
        "VideoCodec": video_codec,
        "AudioCodec": audio_codecs,
        "AudioLanguages": audio_languages,
        "SubtitleLanguages": subtitle_languages,
        "Container": container,
    }

    out = template
    for token, value in values.items():
        out = out.replace("{" + token + "}", value or "")

    out = sanitize_name(_collapse(out))
    if not out:
        return None

    ext = (container or "mkv").lstrip(".")
    return f"{out}.{ext}"


# The quality labels *arr writes in the file name carry the resolution as a
# numeric token ("WEBDL-1080p", "Bluray-720p", "[720p x264 ES-EN]"). Only that
# token is Thresherr's to touch.
_RESOLUTION_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z])([0-9]{3,4})p(?![0-9A-Za-z])")


def resolution_in_name(file_name: str) -> str | None:
    """The resolution token the name claims ("720p"), or None when it has none."""
    stem = os.path.splitext(os.path.basename(file_name or ""))[0]
    match = _RESOLUTION_TOKEN_RE.search(stem)
    return f"{match.group(1)}p" if match else None


def retarget_resolution(file_name: str, resolution: str | None) -> str | None:
    """
    The same name with its resolution token corrected to the measured one.

    Returns None when there is nothing to do: the file name carries no
    resolution token (nothing to compare, nothing to correct), the measured
    resolution is unknown, or the name already states it. Everything else in
    the name — title, source, codecs, language tags, *arr's own layout — is
    left exactly as it was.
    """
    if not resolution:
        return None
    stem, ext = os.path.splitext(os.path.basename(file_name or ""))
    match = _RESOLUTION_TOKEN_RE.search(stem)
    if match is None:
        return None
    claimed = f"{match.group(1)}p"
    if claimed.lower() == resolution.lower():
        return None
    return f"{stem[:match.start()]}{resolution}{stem[match.end():]}{ext}"


# 2-letter codes we recognise as languages, taken from the same table that
# feeds short_language(). A run of them joined by "-" or "+" is a language
# token ("ES+EN"); anything else is not ours to touch.
_LANG_CODES = frozenset(code.upper() for code in set(_LANG_SHORT.values()))
_LANGUAGE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2}(?:[-+][A-Z]{2})*)(?![A-Za-z0-9])")


def _language_run(stem: str):
    """The single unambiguous language token in a name, with its span."""
    found = []
    for match in _LANGUAGE_TOKEN_RE.finditer(stem):
        parts = re.split(r"[-+]", match.group(1))
        if all(part in _LANG_CODES for part in parts):
            found.append(match)
    if len(found) != 1:
        return None
    match = found[0]
    return match.group(1), match.start(1), match.end(1)


def retarget_languages(file_name: str, languages) -> str | None:
    """
    The same name with its language token corrected to the measured languages.

    The token is a run of 2-letter codes ("ES-EN", "ES+EN"); the corrected one
    always uses *arr's separator ("+"). Guard: at least one code in the name
    must be a language the file really has, otherwise the run is not a language
    token but part of the title ("The IT Crowd") and nothing is touched.
    Surviving codes keep the order they had; genuinely new ones are appended in
    the measured order.
    """
    if not languages:
        return None
    stem, ext = os.path.splitext(os.path.basename(file_name or ""))
    found = _language_run(stem)
    if not found:
        return None
    token, start, end = found
    declared = re.split(r"[-+]", token)
    measured = [code.upper() for code in languages if code]
    if not any(code in measured for code in declared):
        return None
    corrected = [code for code in declared if code in measured]
    corrected += [code for code in measured if code not in corrected]
    new_token = "+".join(corrected)
    if new_token == token:
        return None
    return f"{stem[:start]}{new_token}{stem[end:]}{ext}"


def unique_dest_path(directory: str, file_name: str) -> str:
    """
    Return directory/file_name, appending " (1)", " (2)", ... when the
    target already exists (same behaviour as Radarr/browsers).
    """
    candidate = os.path.join(directory, file_name)
    if not os.path.exists(candidate):
        return candidate

    stem, ext = os.path.splitext(file_name)
    counter = 1
    while True:
        candidate = os.path.join(directory, f"{stem} ({counter}){ext}")
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def library_naming_mode(library) -> str:
    """Which naming model a library uses: "arr" or "template".

    Decided per library by its *arr pairing: a library with an assigned *arr
    instance keeps *arr's name (Thresherr only corrects the resolution and
    language tokens), while a library with no pairing has no external namer and
    Thresherr builds the name from the user's template. A missing/None
    arr_instance_id is "no pairing", so a mixed setup works.
    """
    if library is not None and getattr(library, "arr_instance_id", None) is not None:
        return "arr"
    return "template"
