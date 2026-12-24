"""Optional cached lyrics translation (free, zero API keys, smart same-language skip)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Sequence

import httpx

from . import APP_USER_AGENT
from .history import get_app_data_dir

if TYPE_CHECKING:
    from .models import LyricsResult

logger = logging.getLogger(__name__)

TRANSLATION_TARGETS: tuple[tuple[str, str], ...] = (
    ("off", "Off"),
    ("en", "English"),
    ("es", "Spanish (Español)"),
    ("pt", "Portuguese (Português)"),
    ("fr", "French (Français)"),
    ("ja", "Japanese (日本語)"),
)
_VALID_TARGETS = frozenset(code for code, _ in TRANSLATION_TARGETS)

_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
_LINE_SEP = "\n"


def normalize_translation_target(value: str) -> str:
    cleaned = (value or "off").strip().lower()
    return cleaned if cleaned in _VALID_TARGETS else "off"


class TranslationCache:
    """Disk-backed JSON cache of translated song lyrics (30-day TTL, instant repeat loads)."""

    _TTL_SEC = 30 * 24 * 3600

    def __init__(self, path: Optional[Path] = None, max_entries: int = 200) -> None:
        self._path = (
            Path(path)
            if path is not None
            else (get_app_data_dir() / "cache" / "translations_cache.json")
        )
        self._max_entries = max(20, int(max_entries))
        self._lock = threading.Lock()
        self._data: Optional[dict[str, dict[str, Any]]] = None

    @staticmethod
    def make_key(lines: Sequence[str], target_lang: str) -> str:
        norm = "\n".join((ln or "").strip() for ln in lines)
        digest = hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:20]
        return f"{target_lang.lower()}::{digest}"

    def _ensure_loaded(self) -> dict[str, dict[str, Any]]:
        if self._data is not None:
            return self._data
        if not self._path.exists():
            self._data = {}
            return self._data
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._data = raw if isinstance(raw, dict) else {}
        except Exception:
            self._data = {}
        return self._data

    def get(self, lines: Sequence[str], target_lang: str) -> Optional[list[str]]:
        key = self.make_key(lines, target_lang)
        with self._lock:
            store = self._ensure_loaded()
            entry = store.get(key)
            if not isinstance(entry, dict):
                return None
            if time.time() - float(entry.get("ts") or 0.0) > self._TTL_SEC:
                store.pop(key, None)
                return None
            items = entry.get("lines")
            if isinstance(items, list) and len(items) == len(lines):
                entry["ts"] = time.time()
                return [str(x or "") for x in items]
            return None

    def put(self, lines: Sequence[str], target_lang: str, translated: Sequence[str]) -> None:
        if len(translated) != len(lines):
            return
        key = self.make_key(lines, target_lang)
        with self._lock:
            store = self._ensure_loaded()
            store[key] = {"ts": time.time(), "lines": [str(x or "") for x in translated]}
            if len(store) > self._max_entries:
                ordered = sorted(store.items(), key=lambda kv: float(kv[1].get("ts") or 0.0))
                for old_k, _ in ordered[: len(store) - self._max_entries]:
                    store.pop(old_k, None)
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self._path)
            except OSError as exc:
                logger.debug("Translation cache write skipped: %s", exc)


_SHARED_TRANSLATION_CACHE: Optional[TranslationCache] = None


def get_shared_translation_cache() -> TranslationCache:
    global _SHARED_TRANSLATION_CACHE
    if _SHARED_TRANSLATION_CACHE is None:
        _SHARED_TRANSLATION_CACHE = TranslationCache()
    return _SHARED_TRANSLATION_CACHE


def _translate_batch_http(
    unique_lines: list[str],
    target_lang: str,
    timeout: float = 6.0,
) -> tuple[list[str], str]:
    """Translate a list of unique lyric lines in 1–2 batched HTTP requests.

    Returns ``(translated_lines, detected_source_lang)``.
    """
    if not unique_lines:
        return [], ""

    # Chunk so each request stays comfortably under ~2500 characters
    chunks: list[list[str]] = []
    cur_chunk: list[str] = []
    cur_chars = 0
    for ln in unique_lines:
        if cur_chunk and cur_chars + len(ln) + 1 > 2200:
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_chars = 0
        cur_chunk.append(ln)
        cur_chars += len(ln) + 1
    if cur_chunk:
        chunks.append(cur_chunk)

    translated_all: list[str] = []
    detected_lang = ""
    headers = {"User-Agent": APP_USER_AGENT}

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
        for chunk in chunks:
            joined = _LINE_SEP.join(chunk)
            resp = client.get(
                _TRANSLATE_URL,
                params={
                    "client": "gtx",
                    "sl": "auto",
                    "tl": target_lang,
                    "dt": "t",
                    "q": joined,
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, list) or not payload:
                translated_all.extend([""] * len(chunk))
                continue

            if not detected_lang and len(payload) > 2 and isinstance(payload[2], str):
                detected_lang = payload[2].strip().lower()

            segments = payload[0]
            if not isinstance(segments, list):
                translated_all.extend([""] * len(chunk))
                continue

            merged = "".join(
                str(seg[0]) for seg in segments if isinstance(seg, list) and seg and seg[0] is not None
            )
            split_lines = merged.splitlines()
            if len(split_lines) == len(chunk):
                translated_all.extend(ln.strip() for ln in split_lines)
            else:
                # Pad/trim safely if upstream merged/split a line
                padded = [ln.strip() for ln in split_lines[: len(chunk)]]
                while len(padded) < len(chunk):
                    padded.append("")
                translated_all.extend(padded)

    return translated_all, detected_lang


def translate_lines(
    lines: Sequence[str],
    target_lang: str,
    cache: Optional[TranslationCache] = None,
    timeout: float = 6.0,
) -> list[str]:
    """Translate lyric lines to ``target_lang`` with deduplication, caching, and same-language skip."""
    target = normalize_translation_target(target_lang)
    if target == "off" or not lines:
        return ["" for _ in lines]

    c = cache if cache is not None else get_shared_translation_cache()
    cached = c.get(lines, target)
    if cached is not None:
        return cached

    # Deduplicate repeated chorus lines before sending over HTTP
    unique_order: list[str] = []
    seen: set[str] = set()
    for ln in lines:
        cleaned = (ln or "").strip()
        if not cleaned or cleaned in ("♪", "♪  •  •  •  ♪"):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            unique_order.append(cleaned)

    if not unique_order:
        return ["" for _ in lines]

    try:
        translated_unique, detected_lang = _translate_batch_http(unique_order, target, timeout=timeout)
    except Exception as exc:
        logger.debug("Lyrics translation skipped (%s): %s", target, exc)
        return ["" for _ in lines]

    # Skip redundant translations when the song is ALREADY in the target language!
    base_detected = detected_lang.split("-")[0] if detected_lang else ""
    if base_detected == target:
        empty = ["" for _ in lines]
        c.put(lines, target, empty)
        return empty

    mapping: dict[str, str] = {}
    for orig, tr in zip(unique_order, translated_unique):
        if tr and tr.strip().lower() != orig.strip().lower():
            mapping[orig] = tr.strip()
        else:
            mapping[orig] = ""

    result = [mapping.get((ln or "").strip(), "") for ln in lines]
    c.put(lines, target, result)
    return result


def precompute_translation(result: "LyricsResult", target_lang: str) -> "LyricsResult":
    """Populate ``result.translated_lines`` off the Qt UI thread when translation is enabled."""
    target = normalize_translation_target(target_lang)
    if target == "off" or result is None or not result.is_synced:
        return result
    if result.translated_lines is not None and result.translated_lang == target:
        return result
    result.translated_lines = translate_lines([ln.text for ln in result.synced_lines], target)
    result.translated_lang = target
    return result
