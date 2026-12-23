"""Offline pronunciation / romanization for non-Latin lyrics (Japanese, Korean, Chinese, Cyrillic, etc.).

Libraries are lazy-loaded on first use so English/Spanish/Latin tracks incur zero RAM overhead.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Optional, Sequence

logger = logging.getLogger(__name__)

ROMANIZATION_MODES: tuple[str, ...] = ("off", "dual", "replace")

_KANA_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF\u31F0-\u31FF\uFF66-\uFF9F]")
_HANGUL_RE = re.compile(r"[\uAC00-\uD7AF\u1100-\u11FF\u3130-\u318F]")
_CJK_RE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF]")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?)\]\}”])")
_SPACE_AFTER_OPEN_RE = re.compile(r"([(\[\{“])\s+")

_JP_PUNCT_MAP = str.maketrans(
    {
        "、": ", ",
        "。": ". ",
        "！": "! ",
        "？": "? ",
        "「": "“",
        "」": "”",
        "『": "“",
        "』": "”",
        "（": "(",
        "）": ")",
        "・": " ",
        "〜": "~",
        "～": "~",
        "　": " ",
        "，": ", ",
        "．": ". ",
    }
)

_KAKASI_INSTANCE = None
_KAKASI_FAILED = False


def normalize_romanization_mode(value: str) -> str:
    cleaned = (value or "dual").strip().lower()
    return cleaned if cleaned in ROMANIZATION_MODES else "dual"


def has_non_latin_letters(text: str) -> bool:
    """Return True if ``text`` contains any non-Latin alphabetic/ideographic characters."""
    for ch in text:
        if not ch.isalpha():
            continue
        code = ord(ch)
        if code <= 0x024F or (0x1E00 <= code <= 0x1EFF):
            # Basic Latin, Latin-1 Supplement, Latin Extended A/B/Additional (covers EN/ES/FR/DE/PT/VI/etc.)
            continue
        name = unicodedata.name(ch, "")
        if "LATIN" not in name:
            return True
    return False


def detect_lyrics_script(lines: Sequence[str]) -> Optional[str]:
    """Detect the dominant non-Latin script across a full song's lyrics.

    Scanning the entire song ensures an all-Kanji line inside a Japanese song is
    still converted to Japanese Romaji rather than Chinese Pinyin.
    """
    joined = "\n".join(ln for ln in lines if ln)
    if not joined or not has_non_latin_letters(joined):
        return None
    if _KANA_RE.search(joined):
        return "ja"
    if _HANGUL_RE.search(joined):
        return "ko"
    if _CJK_RE.search(joined):
        return "zh"
    return "other"


def _clean_spacing(text: str) -> str:
    s = _MULTI_SPACE_RE.sub(" ", text).strip()
    s = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", s)
    s = _SPACE_AFTER_OPEN_RE.sub(r"\1", s)
    return s.strip()


def _get_kakasi():
    global _KAKASI_INSTANCE, _KAKASI_FAILED
    if _KAKASI_INSTANCE is not None:
        return _KAKASI_INSTANCE
    if _KAKASI_FAILED:
        return None
    try:
        import pykakasi

        _KAKASI_INSTANCE = pykakasi.kakasi()
        return _KAKASI_INSTANCE
    except Exception as exc:
        _KAKASI_FAILED = True
        logger.debug("pykakasi unavailable: %s", exc)
        return None


def _romanize_japanese(text: str) -> str:
    kks = _get_kakasi()
    if kks is None:
        return _romanize_anyascii(text)
    normalized = text.translate(_JP_PUNCT_MAP)
    tokens = kks.convert(normalized)
    out_parts: list[str] = []
    for item in tokens:
        orig = item.get("orig", "")
        if not orig.strip():
            continue
        # Preserve pure ASCII/Latin words verbatim (e.g. English hooks inside J-Pop)
        if not has_non_latin_letters(orig):
            out_parts.append(orig.strip())
            continue
        rom = (item.get("hepburn") or "").strip()
        if rom:
            out_parts.append(rom)
    return _clean_spacing(" ".join(out_parts))


def _romanize_korean(text: str) -> str:
    try:
        import koroman

        return _clean_spacing(koroman.romanize(text))
    except Exception as exc:
        logger.debug("koroman unavailable, falling back to anyascii: %s", exc)
        return _romanize_anyascii(text)


def _romanize_chinese(text: str) -> str:
    try:
        from pypinyin import Style, lazy_pinyin

        normalized = text.translate(_JP_PUNCT_MAP)
        # Split into CJK vs non-CJK runs so English words & spacing stay crisp
        parts: list[str] = []
        for segment in re.split(r"([\u4E00-\u9FFF\u3400-\u4DBF]+)", normalized):
            if not segment:
                continue
            if _CJK_RE.search(segment):
                syls = lazy_pinyin(segment, style=Style.NORMAL, errors="ignore")
                if syls:
                    parts.append(" ".join(syls))
            elif segment.strip():
                parts.append(segment.strip())
        return _clean_spacing(" ".join(parts))
    except Exception as exc:
        logger.debug("pypinyin unavailable, falling back to anyascii: %s", exc)
        return _romanize_anyascii(text)


def _romanize_anyascii(text: str) -> str:
    try:
        import anyascii

        return _clean_spacing(anyascii.anyascii(text.translate(_JP_PUNCT_MAP)))
    except Exception as exc:
        logger.debug("anyascii unavailable: %s", exc)
        return ""


def romanize_line(text: str, script_hint: Optional[str] = None) -> str:
    """Return Latin pronunciation for ``text``, or ``""`` if already Latin / unchanged."""
    cleaned = (text or "").strip()
    if not cleaned or not has_non_latin_letters(cleaned):
        return ""

    # Determine per-line script using song-level hint for CJK disambiguation
    if _KANA_RE.search(cleaned):
        script = "ja"
    elif _HANGUL_RE.search(cleaned):
        script = "ko"
    elif _CJK_RE.search(cleaned):
        script = script_hint if script_hint in ("ja", "zh") else "zh"
    else:
        script = "other"

    if script == "ja":
        result = _romanize_japanese(cleaned)
    elif script == "ko":
        result = _romanize_korean(cleaned)
    elif script == "zh":
        result = _romanize_chinese(cleaned)
    else:
        result = _romanize_anyascii(cleaned)

    if not result or result.lower() == cleaned.lower():
        return ""
    return result


def romanize_lines(lines: Sequence[str]) -> list[str]:
    """Romanize a full sequence of lyric lines with song-level script detection.

    Returns a list of equal length where each item is the pronunciation string (or ``""``
    if that line is already Latin/instrumental).
    """
    script = detect_lyrics_script(lines)
    if script is None:
        return ["" for _ in lines]
    return [romanize_line(ln, script_hint=script) for ln in lines]
