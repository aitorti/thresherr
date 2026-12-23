"""Signature / spam detection over ffprobe metadata (pure, no project imports).

Inspired by eMuwarr's spam_signatures: looks for sites, channels, handles and
credits in container title/tags, stream titles/tags and attachment names.
Language qualifiers like "(Latin America)" are NOT spam.
"""
from __future__ import annotations

import re
from typing import Any, Optional

AD_MAX_LINES = 3

_SITES = (
    "rarbg", "yts", "yify", "eztv", "ettv", "torrentgalaxy", "tgx", "1337x",
    "psarips", "mkvcage", "mejortorrent", "divxtotal", "dontorrent", "elitetorrent",
    "grantorrent", "newpct", "pctfenix", "pctnew", "atomixhq", "todotorrents",
    "cinecalidad", "cuevana", "hdfull", "pelisplus",
)

_TLDS = (
    "com", "net", "org", "info", "biz", "xyz", "club", "site", "top", "online",
    "link", "vip", "ws", "cx", "io", "cc", "to", "tv", "es", "eu", "ru", "li",
    "nu", "se",
)

_PATTERNS = (
    ("site", re.compile(r"(?:https?://|www\.)[^\s\]\[)(<>\"']+", re.IGNORECASE)),
    ("site", re.compile(
        r"(?<![\w@-])[a-z0-9][a-z0-9-]{2,62}\.(?:" + "|".join(_TLDS) + r")"
        r"(?![\w-]|\.(?!(?:jpe?g|png|gif|webp|bmp|txt|nfo|mkv|mp4|srt|ass)\b)\w)",
        re.IGNORECASE,
    )),
    ("channel", re.compile(r"\bt\.me/\S+|\bdiscord\.gg/\S+|\btelegram\b|\bwhatsapp\b", re.IGNORECASE)),
    ("handle", re.compile(r"(?<![\w@])@[A-Za-z_][\w.]{2,}")),
    ("credit", re.compile(
        r"\b(?:ripped|rip|ripeado|ripeada|encoded|codificado|comprimido|uploaded|subido|subida|"
        r"montado|montada|remuxed|remuxeado|traducido|traducidos|subtitulado|subtitulados|"
        r"sincronizado|sincronizados|editado|compartido|aportado|presented|brought\s+to\s+you)"
        r"[\s._-]*(?:by|por)\b[\s:._-]*[^\s:._-]\S*|\bcortes[ií]a\s+de\s+\S+",
        re.IGNORECASE,
    )),
    ("credit", re.compile(r"\b(?:by|por)\s*:\s*\S+", re.IGNORECASE)),
    ("credit", re.compile(r"(?<![A-Za-z])by(?:_[A-Za-z0-9]{3,}|[A-Z][A-Za-z0-9]{2,})")),
    ("site", re.compile(r"(?<![a-z0-9])(?:" + "|".join(_SITES) + r")(?![a-z0-9])", re.IGNORECASE)),
)

_TECHNICAL_TAGS = re.compile(
    r"^(?:_STATISTICS.*|BPS.*|DURATION.*|NUMBER_OF_.*|SOURCE_ID.*|ENCODER.*|HANDLER_NAME|"
    r"VENDOR_ID|CREATION_TIME|IMDB|TMDB|TVDB.*|FILENAME|MIMETYPE|LANGUAGE|WRITING_APP|"
    r"WRITING_DATE.*)$",
    re.IGNORECASE,
)


_BRACKET_GROUP_RE = re.compile(r"\[([A-Za-z0-9][A-Za-z0-9_-]{1,29})\]")
_GROUP_ALLOW = {
    "original", "vo", "vose", "vos", "es", "en", "spa", "latam", "eng",
    "castellano", "espanol", "español", "latino", "latinoamerica",
    "sub", "subs", "subtitulo", "subtitulos", "subtítulos",
    "forced", "forzado", "forzada", "sdh", "cc", "hi", "full", "completo",
    "multi", "dual", "audio", "video", "hdr", "sdr", "dv", "remux",
}


def _group_signature(text: str) -> Optional[str]:
    """A bracketed release/group tag like [toni32], unless it is a known
    semantic marker ([Original], [Forced], [SDH], [ES]...)."""
    for m in _BRACKET_GROUP_RE.finditer(text):
        token = m.group(1).strip().lower()
        if token in _GROUP_ALLOW:
            continue
        if re.fullmatch(r"\d{3,4}p", token):
            continue
        if re.fullmatch(r"(?:x|h)26[45]|hevc|avc|aac|ac3|eac3|dts|webrip|web-?dl|bluray|hdtv|remux|proper|repack", token):
            continue
        return m.group(0)
    return None


def classify(text: Any) -> Optional[tuple[str, str]]:
    if not isinstance(text, str) or not text.strip():
        return None
    for rule, pattern in _PATTERNS:
        found = pattern.search(text)
        if found:
            return rule, found.group(0).strip(" .,;:-_")
    group = _group_signature(text)
    if group:
        return "group", group
    return None


def signature_in(text: Any) -> Optional[str]:
    found = classify(text)
    return found[1] if found else None


def find_metadata_spam(probe: dict) -> list[dict]:
    """Every signature in an ffprobe JSON document (format + streams)."""
    findings: list[dict] = []
    fmt = probe.get("format") or {}
    for name, value in (fmt.get("tags") or {}).items():
        if not isinstance(value, str) or _TECHNICAL_TAGS.match(str(name)):
            continue
        found = classify(value)
        if found:
            kind = "title" if str(name).lower() in ("title", "movie") else "tag"
            findings.append({"kind": kind, "name": name, "value": value,
                             "match": found[1], "rule": found[0]})

    for stream in probe.get("streams") or []:
        stype = stream.get("codec_type")
        idx = stream.get("index")
        tags = stream.get("tags") or {}
        if stype == "attachment":
            filename = tags.get("filename") or stream.get("filename") or ""
            found = classify(filename)
            if found:
                findings.append({"kind": "attachment", "stream_index": idx, "value": filename,
                                 "match": found[1], "rule": found[0]})
            continue
        title = tags.get("title")
        if isinstance(title, str):
            found = classify(title)
            if found:
                findings.append({"kind": "track_name", "stream_index": idx, "track_type": stype,
                                 "value": title, "match": found[1], "rule": found[0]})
        for name, value in tags.items():
            if str(name).lower() == "title" or not isinstance(value, str):
                continue
            if _TECHNICAL_TAGS.match(str(name)):
                continue
            found = classify(value)
            if found:
                findings.append({"kind": "tag", "stream_index": idx, "track_type": stype,
                                 "name": name, "value": value, "match": found[1], "rule": found[0]})
    return findings


def remove_spam(text: str) -> str:
    """Remove signature matches from a string, keeping legitimate qualifiers.

    Parenthesised text is only dropped when it matches a signature (e.g.
    ``(www.example.com)``); ``(Latin America)`` stays intact.
    """
    if not isinstance(text, str) or not text.strip():
        return ""

    def _drop_if_spam(match: re.Match) -> str:
        seg = match.group(0)
        return "" if classify(seg) else seg

    out = re.sub(r"\[[^\]]*\]", _drop_if_spam, text)
    out = re.sub(r"\([^)]*\)", _drop_if_spam, out)
    for _, pattern in _PATTERNS:
        out = pattern.sub("", out)
    out = re.sub(r"\s{2,}", " ", out).strip(" -_.:;,")
    return out
