"""Offline pronunciation / romanization for non-Latin lyrics (Japanese, Korean, Chinese, Cyrillic, etc.).

Libraries are lazy-loaded on first use so English/Spanish/Latin tracks incur zero RAM overhead,
and pykakasi's ~91 MB Kanji dictionary is automatically unloaded after idle periods.
"""

from __future__ import annotations

import ctypes
import gc
import logging
import re
import sys
import threading
import unicodedata
from typing import TYPE_CHECKING, Optional, Sequence

if TYPE_CHECKING:
    from .models import LyricsResult

logger = logging.getLogger(__name__)

ROMANIZATION_MODES: tuple[str, ...] = ("off", "dual", "replace")
KAKASI_IDLE_UNLOAD_SEC: float = 60.0

_NON_LATIN_CANDIDATE_RE = re.compile(r"[^\x00-\u024F\u1E00-\u1EFF]")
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

_KAKASI_LOCK = threading.Lock()
_KAKASI_INSTANCE = None
_KAKASI_FAILED = False
_KAKASI_UNLOAD_TIMER: Optional[threading.Timer] = None


def normalize_romanization_mode(value: str) -> str:
    cleaned = (value or "dual").strip().lower()
    return cleaned if cleaned in ROMANIZATION_MODES else "dual"


def has_non_latin_letters(text: str) -> bool:
    """Fast check for whether ``text`` contains any non-Latin alphabetic/ideographic characters."""
    if not text or not _NON_LATIN_CANDIDATE_RE.search(text):
        return False
    for match in _NON_LATIN_CANDIDATE_RE.finditer(text):
        ch = match.group(0)
        if not ch.isalpha():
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


def _trim_process_working_set() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.kernel32.SetProcessWorkingSetSize(-1, -1, -1)
    except Exception:
        pass


def _schedule_kakasi_unload_locked() -> None:
    global _KAKASI_UNLOAD_TIMER
    if _KAKASI_UNLOAD_TIMER is not None:
        _KAKASI_UNLOAD_TIMER.cancel()
        _KAKASI_UNLOAD_TIMER = None
    if KAKASI_IDLE_UNLOAD_SEC <= 0:
        return
    timer = threading.Timer(KAKASI_IDLE_UNLOAD_SEC, unload_romanizer_caches, args=("idle",))
    timer.daemon = True
    timer.start()
    _KAKASI_UNLOAD_TIMER = timer


def unload_romanizer_caches(reason: str = "idle") -> bool:
    """Release pykakasi's ~91 MB in-memory Kanji dictionary when idle or shutting down."""
    global _KAKASI_INSTANCE, _KAKASI_UNLOAD_TIMER
    freed = False
    with _KAKASI_LOCK:
        if _KAKASI_UNLOAD_TIMER is not None:
            _KAKASI_UNLOAD_TIMER.cancel()
            _KAKASI_UNLOAD_TIMER = None
        if _KAKASI_INSTANCE is not None:
            _KAKASI_INSTANCE = None
            freed = True
        try:
            import pykakasi.kanji as _kj

            if hasattr(_kj, "Kanwa") and isinstance(getattr(_kj.Kanwa, "_shared_state", None), dict):
                if _kj.Kanwa._shared_state.get("_jisyo_table") is not None:
                    _kj.Kanwa._shared_state["_jisyo_table"] = None
                    freed = True
            if hasattr(_kj, "Itaiji") and isinstance(getattr(_kj.Itaiji, "_shared_state", None), dict):
                if _kj.Itaiji._shared_state.get("_itaijidict") is not None:
                    _kj.Itaiji._shared_state["_itaijidict"] = None
                    freed = True
        except Exception:
            pass
    if freed:
        gc.collect()
        _trim_process_working_set()
        logger.info("Unloaded Japanese Kanji romanizer dictionary (%s) to reclaim RAM", reason)
    return freed


def _get_kakasi_locked():
    global _KAKASI_INSTANCE, _KAKASI_FAILED
    if _KAKASI_INSTANCE is not None:
        _schedule_kakasi_unload_locked()
        return _KAKASI_INSTANCE
    if _KAKASI_FAILED:
        return None
    try:
        import pykakasi

        _KAKASI_INSTANCE = pykakasi.kakasi()
        _schedule_kakasi_unload_locked()
        return _KAKASI_INSTANCE
    except Exception as exc:
        _KAKASI_FAILED = True
        logger.debug("pykakasi unavailable: %s", exc)
        return None


def _romanize_japanese(text: str) -> str:
    with _KAKASI_LOCK:
        kks = _get_kakasi_locked()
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
    """Romanize a full sequence of lyric lines with song-level script detection & deduplication.

    Returns a list of equal length where each item is the pronunciation string (or ``""``
    if that line is already Latin/instrumental).
    """
    script = detect_lyrics_script(lines)
    if script is None:
        return ["" for _ in lines]

    cache: dict[str, str] = {}
    out: list[str] = []
    for ln in lines:
        key = (ln or "").strip()
        if not key:
            out.append("")
            continue
        cached = cache.get(key)
        if cached is None:
            cached = romanize_line(key, script_hint=script)
            cache[key] = cached
        out.append(cached)
    return out


def precompute_romanization(result: "LyricsResult") -> "LyricsResult":
    """Populate ``result.romanized_lines`` off the Qt UI thread for zero-stall playback."""
    if result is not None and result.is_synced and result.romanized_lines is None:
        result.romanized_lines = romanize_lines([ln.text for ln in result.synced_lines])
    return result
