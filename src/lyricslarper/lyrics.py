"""Synced and plain lyrics fetching (LRCLIB primary + syncedlyrics fallback), LRC parsing & search."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, quote_plus

import httpx

from . import APP_USER_AGENT
from .history import get_app_data_dir
from .models import LyricLine, LyricWord, LyricsResult, TrackInfo, format_timestamp

logger = logging.getLogger(__name__)

LRCLIB_BASE_URL = "https://lrclib.net/api"
LYRICS_OVH_BASE_URL = "https://api.lyrics.ovh/v1"

# Matches LRC timestamps like [01:23.45], [1:23.456], [01:23:45], or [01:23]
_TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
# Matches Enhanced LRC inline word timestamps like <01:23.45>
_ENHANCED_WORD_RE = re.compile(r"<(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?>")
# Matches LRC global offset metadata tag, e.g. [offset:+500] or [offset:-250]
_OFFSET_TAG_RE = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)

# Matches explicit instrumental / karaoke / off-vocal markers in track titles
_INSTRUMENTAL_TITLE_RE = re.compile(
    r"(?:[\(\[]\s*(?:[^)\]]*\b)?(?:instrumental|off\s*vocal|karaoke\s*version|beat\s*version)\b[^\)\]]*[\)\]]|"
    r"\s*[-–—]\s*(?:[^-–—]*\b)?(?:instrumental|off\s*vocal)(?:\s+version|\s+mix)?\s*$)",
    re.IGNORECASE,
)

# Title/artist noise patterns commonly appended by Shazam/SMTC that break strict LRCLIB /api/get lookups
_BRACKET_NOISE_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:feat\.?|ft\.?|featuring|with\s+[^)\]]+|"
    r"\d{4}\s*remaster(?:ed)?|remaster(?:ed)?(?:\s*\d{4})?|"
    r"radio\s*edit|single\s*version|album\s*version|original\s*mix|"
    r"12[\"\u2033']?\s*(?:inch\s*)?version|7[\"\u2033']?\s*(?:inch\s*)?version|"
    r"extended(?:\s*(?:version|mix))?|raw\s*rhymes|demo(?:\s*version)?|"
    r"anniversary(?:\s*edition)?|special\s*edition|expanded(?:\s*edition)?|"
    r"acoustic(?:\s*version)?|live(?:\s*version)?|cover(?:\s*version)?|"
    r"piano\s*version|stripped|unplugged|karaoke|tribute|"
    r"official\s*(?:music\s*)?video|official\s*audio|lyric\s*video|"
    r"deluxe(?:\s*edition)?|bonus\s*track|explicit|clean|mono|stereo)"
    r"[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_DASH_SUFFIX_NOISE_RE = re.compile(
    r"\s*[-–—]\s*(?:\d{4}\s*remaster(?:ed)?|remaster(?:ed)?(?:\s*\d{4})?|"
    r"radio\s*edit|single\s*version|album\s*version|"
    r"12[\"\u2033']?\s*(?:inch\s*)?version|7[\"\u2033']?\s*(?:inch\s*)?version|"
    r"extended(?:\s*(?:version|mix))?|anniversary.*|special\s*edition|"
    r"acoustic(?:\s*version)?|live(?:\s*version)?|cover|stripped|"
    r"bonus\s*track|deluxe.*|from\s+\".*\")$",
    re.IGNORECASE,
)
_INLINE_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$", re.IGNORECASE)


def is_instrumental_title(title: str) -> bool:
    """Return True when the track title explicitly denotes an instrumental/off-vocal version."""
    return bool(_INSTRUMENTAL_TITLE_RE.search((title or "").strip()))


def strip_instrumental_marker(title: str) -> str:
    """Remove explicit instrumental suffix for manual lyrics-picker searches."""
    cleaned = _INSTRUMENTAL_TITLE_RE.sub("", (title or "").strip()).strip()
    return clean_track_title(cleaned) or clean_track_title(title)


def clean_track_title(title: str) -> str:
    """Strip Shazam-style '(feat. ...)', '(Remastered)', '[Official Video]', '- Radio Edit' noise."""
    cleaned = (title or "").strip()
    if not cleaned:
        return ""
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _BRACKET_NOISE_RE.sub("", cleaned).strip()
        cleaned = _DASH_SUFFIX_NOISE_RE.sub("", cleaned).strip()
        cleaned = _INLINE_FEAT_RE.sub("", cleaned).strip()
    return re.sub(r"\s{2,}", " ", cleaned) or (title or "").strip()


_ARTIST_PAREN_FEAT_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)


def clean_artist_name(artist: str) -> str:
    """Return the primary artist name by stripping '(Ft. ...)', 'feat.', and comma collabs."""
    cleaned = (artist or "").strip()
    if not cleaned:
        return ""
    # Strip parenthetical '(Ft. A, B & C)' BEFORE splitting on commas so we never leave
    # dangling unclosed parentheses like 'Artist (Ft. A' in LRCLIB queries.
    cleaned = _ARTIST_PAREN_FEAT_RE.sub("", cleaned).strip()
    cleaned = _INLINE_FEAT_RE.sub("", cleaned).strip()
    # Keep full band names like "Simon & Garfunkel", but take the lead artist on comma splits
    cleaned = re.split(r"\s*[,;]\s*", cleaned, maxsplit=1)[0].strip()
    # Clean any stray unclosed trailing bracket if upstream metadata was truncated
    cleaned = re.sub(r"\s*[\(\[]\s*$", "", cleaned).strip()
    return cleaned or (artist or "").strip()


class LyricsCache:
    """Lightweight JSON disk cache for fetched lyrics so repeat songs load instantly."""

    _TTL_SEC = 30 * 24 * 3600  # 30 days for found lyrics
    _NEG_TTL_SEC = 24 * 3600   # 24 hours for confirmed no-lyrics tracks

    def __init__(
        self,
        path: Optional[Path] = None,
        max_entries: int = 250,
    ) -> None:
        self._path = path if path is not None else (get_app_data_dir() / "cache" / "lyrics_cache.json")
        self._max_entries = max(20, int(max_entries))
        self._lock = threading.Lock()
        self._data: Optional[dict[str, dict[str, Any]]] = None

    @staticmethod
    def _norm_key_part(text: str, *, is_artist: bool = False) -> str:
        if not text:
            return ""
        decomposed = unicodedata.normalize("NFKD", text)
        ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
        if is_artist:
            # Unify Spanish/Portuguese "A y B" with "A & B" so SMTC & Shazam share cache entries
            ascii_ish = re.sub(r"\s+y\s+", " & ", ascii_ish)
        cleaned = re.sub(r"[^a-z0-9&]+", " ", ascii_ish)
        return re.sub(r"\s+", " ", cleaned).strip()

    @classmethod
    def make_key(cls, title: str, artist: str) -> str:
        t = cls._norm_key_part(clean_track_title(title))
        a = cls._norm_key_part(clean_artist_name(artist), is_artist=True)
        return f"{a}||{t}"

    def _ensure_loaded(self) -> dict[str, dict[str, Any]]:
        if self._data is not None:
            return self._data
        if not self._path.exists():
            self._data = {}
            return self._data
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
            else:
                self._data = {}
        except Exception as exc:
            logger.debug("Lyrics cache read skipped: %s", exc)
            self._data = {}
        return self._data

    def get(self, title: str, artist: str) -> Optional[tuple[LyricsResult, Optional[float]]]:
        key = self.make_key(title, artist)
        if not key or key.endswith("||"):
            return None
        with self._lock:
            store = self._ensure_loaded()
            entry = store.get(key)
            if not entry:
                return None
            saved_at = float(entry.get("ts") or 0.0)
            is_miss = bool(entry.get("miss", False))
            ttl = self._NEG_TTL_SEC if is_miss else self._TTL_SEC
            if time.time() - saved_at > ttl:
                store.pop(key, None)
                return None
            if is_miss:
                return (LyricsResult(source="none"), None)
            entry["ts"] = time.time()
            raw_lines = entry.get("synced_lines") or []
            synced_lines = []
            for item in raw_lines:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                words: tuple[LyricWord, ...] = ()
                if len(item) >= 3 and isinstance(item[2], list):
                    words = tuple(
                        LyricWord(time_sec=float(w[0]), text=str(w[1]))
                        for w in item[2]
                        if isinstance(w, (list, tuple)) and len(w) >= 2
                    )
                synced_lines.append(
                    LyricLine(time_sec=float(item[0]), text=str(item[1]), words=words)
                )
            dur = entry.get("duration_sec")
            duration_sec = float(dur) if isinstance(dur, (int, float)) else None
            result = LyricsResult(
                synced_lines=synced_lines,
                plain_lyrics=str(entry.get("plain_lyrics") or ""),
                source=str(entry.get("source") or "LRCLIB"),
                instrumental=bool(entry.get("instrumental", False)),
                duration_sec=duration_sec,
            )
            return (result, duration_sec)

    def put_miss(self, title: str, artist: str) -> None:
        """Record a 24h negative cache hit for a track confirmed to have no lyrics."""
        key = self.make_key(title, artist)
        if not key or key.endswith("||"):
            return
        with self._lock:
            store = self._ensure_loaded()
            store[key] = {"ts": time.time(), "miss": True}
            if len(store) > self._max_entries:
                ordered = sorted(store.items(), key=lambda kv: float(kv[1].get("ts") or 0.0))
                for old_k, _ in ordered[: len(store) - self._max_entries]:
                    store.pop(old_k, None)
            self._persist_locked(store)

    def put(
        self,
        title: str,
        artist: str,
        result: LyricsResult,
        duration_sec: Optional[float] = None,
    ) -> None:
        if not result.has_lyrics and not result.instrumental:
            return
        key = self.make_key(title, artist)
        if not key or key.endswith("||"):
            return
        with self._lock:
            store = self._ensure_loaded()
            store[key] = {
                "ts": time.time(),
                "source": result.source,
                "instrumental": bool(result.instrumental),
                "plain_lyrics": result.plain_lyrics,
                "synced_lines": [
                    (
                        [ln.time_sec, ln.text, [[w.time_sec, w.text] for w in ln.words]]
                        if ln.words
                        else [ln.time_sec, ln.text]
                    )
                    for ln in result.synced_lines
                ],
                "duration_sec": float(duration_sec) if duration_sec is not None else None,
            }
            if len(store) > self._max_entries:
                ordered = sorted(store.items(), key=lambda kv: float(kv[1].get("ts") or 0.0))
                for old_k, _ in ordered[: len(store) - self._max_entries]:
                    store.pop(old_k, None)
            self._persist_locked(store)

    def _persist_locked(self, store: dict[str, dict[str, Any]]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.debug("Lyrics cache write skipped: %s", exc)


_SHARED_LYRICS_CACHE: Optional[LyricsCache] = None


def get_shared_lyrics_cache() -> LyricsCache:
    global _SHARED_LYRICS_CACHE
    if _SHARED_LYRICS_CACHE is None:
        _SHARED_LYRICS_CACHE = LyricsCache()
    return _SHARED_LYRICS_CACHE


def build_music_search_urls(track: TrackInfo) -> dict[str, str]:
    """Build quick search URLs for Spotify and YouTube from track metadata."""
    q = quote_plus(f"{track.artist} {track.title}".strip())
    return {
        "spotify": f"https://open.spotify.com/search/{q}",
        "youtube": f"https://www.youtube.com/results?search_query={q}",
    }


@dataclass
class LyricsCandidate:
    """A selectable lyrics search match from LRCLIB."""

    title: str
    artist: str
    album: str
    duration_sec: Optional[float]
    result: LyricsResult

    @property
    def summary_label(self) -> str:
        badge = "Synced" if self.result.is_synced else ("Instrumental" if self.result.instrumental else "Plain")
        dur = f" • {format_timestamp(self.duration_sec)}" if self.duration_sec else ""
        album = f" — {self.album}" if self.album else ""
        return f"[{badge}] {self.title} — {self.artist}{album}{dur}"


def _parse_enhanced_words(
    raw_text: str,
    line_time: float,
    global_offset_sec: float,
) -> tuple[str, tuple[LyricWord, ...]]:
    """Parse Enhanced LRC ``<mm:ss.xx>word`` inline tags into clean text + timed word tuple."""
    matches = list(_ENHANCED_WORD_RE.finditer(raw_text))
    if not matches:
        return raw_text.strip(), ()

    words: list[LyricWord] = []
    # Optional untagged prefix before the first <mm:ss.xx>
    prefix = raw_text[: matches[0].start()]
    if prefix.strip():
        words.append(LyricWord(time_sec=round(max(0.0, line_time - global_offset_sec), 4), text=prefix.strip()))

    for idx, m in enumerate(matches):
        minutes = int(m.group(1))
        seconds = int(m.group(2))
        frac_str = m.group(3)
        frac_sec = int(frac_str) / (10 ** len(frac_str)) if frac_str else 0.0
        wt = max(0.0, minutes * 60.0 + seconds + frac_sec - global_offset_sec)
        seg_start = m.end()
        seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
        seg = raw_text[seg_start:seg_end]
        if seg:
            words.append(LyricWord(time_sec=round(wt, 4), text=seg))

    clean_text = _ENHANCED_WORD_RE.sub("", raw_text)
    clean_text = re.sub(r"\s{2,}", " ", clean_text).strip()
    return clean_text, tuple(words)


def parse_lrc(lrc_text: str) -> list[LyricLine]:
    """Parse an LRC string into a chronologically sorted list of ``LyricLine`` items.

    Supports:
    - ``[mm:ss.xx]``, ``[mm:ss.xxx]``, ``[mm:ss.x]``, ``[mm:ss:xx]``, and ``[mm:ss]``
    - Enhanced LRC inline word-level timestamps ``<mm:ss.xx>word``
    - Multiple timestamps on a single line (e.g., repeated chorus lines)
    - ``[offset:±ms]`` global offset tag (positive values shift lyrics earlier)
    - Skipping non-timestamped metadata tags (``[ar:...]``, ``[ti:...]``, etc.)
    """
    if not lrc_text or not lrc_text.strip():
        return []

    global_offset_sec = 0.0
    raw_entries: list[tuple[float, int, str, tuple[LyricWord, ...]]] = []
    order_counter = 0

    for raw_line in lrc_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        offset_match = _OFFSET_TAG_RE.match(line)
        if offset_match:
            try:
                global_offset_sec = int(offset_match.group(1)) / 1000.0
            except ValueError:
                pass
            continue

        matches = list(_TIMESTAMP_RE.finditer(line))
        if not matches:
            continue

        raw_lyric_text = _TIMESTAMP_RE.sub("", line).strip()

        for m in matches:
            minutes = int(m.group(1))
            seconds = int(m.group(2))
            frac_str = m.group(3)
            frac_sec = int(frac_str) / (10 ** len(frac_str)) if frac_str else 0.0
            raw_time = minutes * 60.0 + seconds + frac_sec
            lyric_text, words = _parse_enhanced_words(raw_lyric_text, raw_time, global_offset_sec)
            raw_entries.append((raw_time, order_counter, lyric_text, words))
            order_counter += 1

    # Apply global offset (LRC spec: positive offset makes lyrics appear earlier)
    parsed: list[tuple[float, int, str, tuple[LyricWord, ...]]] = []
    for raw_time, idx, text, words in raw_entries:
        adjusted_time = max(0.0, raw_time - global_offset_sec)
        parsed.append((adjusted_time, idx, text, words))

    parsed.sort(key=lambda item: (item[0], item[1]))

    # Collapse consecutive empty instrumental markers so timestamps stay clean
    result: list[LyricLine] = []
    for t, _, text, words in parsed:
        if not text and result and not result[-1].text:
            continue
        result.append(LyricLine(time_sec=round(t, 4), text=text, words=words))

    return result


def extract_lyrics_from_lrclib_payload(payload: dict[str, Any]) -> LyricsResult:
    """Convert a single LRCLIB JSON record into a ``LyricsResult``."""
    instrumental = bool(payload.get("instrumental", False))
    synced_raw = payload.get("syncedLyrics") or ""
    plain_raw = (payload.get("plainLyrics") or "").strip()
    raw_dur = payload.get("duration")
    dur_sec = float(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else None

    synced_lines = parse_lrc(synced_raw) if synced_raw else []
    return LyricsResult(
        synced_lines=synced_lines,
        plain_lyrics=plain_raw,
        source="lrclib",
        instrumental=instrumental,
        duration_sec=dur_sec,
    )


def _synced_lyrics_span_ok(
    synced_lines: list[LyricLine],
    duration_sec: Optional[float],
) -> bool:
    """Return False when synced lyrics stop far too early (e.g., an 85s teaser tagged as 200s)."""
    if len(synced_lines) < 3:
        return False
    if duration_sec is not None and duration_sec >= 120.0:
        last_ts = synced_lines[-1].time_sec
        if last_ts < duration_sec * 0.55:
            return False
    return True


def _pick_best_lrclib_candidate(
    candidates: list[dict[str, Any]],
    duration_sec: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Choose the best match from LRCLIB /api/search results, rejecting truncated teasers."""
    if not candidates:
        return None

    def score(item: dict[str, Any]) -> tuple[int, int, int, float, int, int]:
        synced_raw = (item.get("syncedLyrics") or "").strip()
        has_synced = 1 if synced_raw else 0
        has_plain = 1 if (item.get("plainLyrics") or "").strip() else 0
        item_dur_raw = item.get("duration")
        item_dur = float(item_dur_raw) if isinstance(item_dur_raw, (int, float)) and item_dur_raw > 0 else None

        parsed_lines = parse_lrc(synced_raw) if synced_raw else []
        line_count = len(parsed_lines)
        target_dur = duration_sec if duration_sec is not None else item_dur
        full_cov = 1 if (has_synced and _synced_lyrics_span_ok(parsed_lines, target_dur)) else 0

        if duration_sec is not None and item_dur is not None:
            diff = abs(item_dur - float(duration_sec))
            dur_close = 1 if diff <= 12.0 else 0
            dur_score = -diff
        else:
            # Without a known duration, prefer full-length album tracks (>=115s) over 60–95s teasers/snippets
            dur_close = 1 if (item_dur is not None and item_dur >= 115.0 and line_count >= 15) else 0
            dur_score = float(min(line_count, 120))

        return (has_synced, full_cov, dur_close, dur_score, line_count, has_plain)

    best = max(candidates, key=score)
    if (
        (best.get("syncedLyrics") or "").strip()
        or (best.get("plainLyrics") or "").strip()
        or best.get("instrumental")
    ):
        return best
    return None


class LyricsFetcher:
    """Fetches synced (or fallback plain) lyrics from LRCLIB with syncedlyrics fallback."""

    def __init__(self, timeout: float = 8.0, cache: Optional[LyricsCache] = None) -> None:
        self.timeout = timeout
        self._headers = {
            "User-Agent": APP_USER_AGENT,
            "Accept": "application/json",
        }
        self._cache = cache
        self._shared_lrclib_client: Optional[httpx.Client] = None

    def __enter__(self) -> "LyricsFetcher":
        self._shared_lrclib_client = httpx.Client(
            base_url=LRCLIB_BASE_URL,
            headers=self._headers,
            timeout=self.timeout,
            follow_redirects=True,
        )
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()

    def close(self) -> None:
        if self._shared_lrclib_client is not None:
            try:
                self._shared_lrclib_client.close()
            except Exception:
                pass
            self._shared_lrclib_client = None

    def fetch_fast_lrclib(
        self, track: TrackInfo, use_cache: bool = True
    ) -> tuple[LyricsResult, bool]:
        """Fast lookup using only local cache + LRCLIB (skips slow syncedlyrics/lyrics.ovh).

        Returns ``(result, from_cache)`` so callers can distinguish a cached negative miss
        from a fresh LRCLIB miss that still warrants a one-time fallback check.
        """
        cache = self._cache if self._cache is not None else (get_shared_lyrics_cache() if use_cache else None)
        if use_cache and cache is not None and track.title:
            cached = cache.get(track.title, track.artist)
            if cached is not None:
                cached_res, cached_dur = cached
                dur_mismatch = (
                    track.duration_sec is not None
                    and cached_dur is not None
                    and abs(cached_dur - track.duration_sec) > 12.0
                )
                truncated_cache = (
                    track.duration_sec is not None
                    and cached_res.is_synced
                    and not _synced_lyrics_span_ok(cached_res.synced_lines, track.duration_sec)
                )
                if not dur_mismatch and not truncated_cache:
                    if track.duration_sec is None and cached_dur is not None:
                        track.duration_sec = cached_dur
                    logger.info("Lyrics cache hit for %s (%s)", track.display_name, cached_res.source)
                    return cached_res, True

        lrclib_result = self._fetch_from_lrclib(track)
        if lrclib_result and (lrclib_result.has_lyrics or lrclib_result.instrumental):
            if use_cache and cache is not None:
                cache.put(
                    track.title,
                    track.artist,
                    lrclib_result,
                    duration_sec=lrclib_result.duration_sec or track.duration_sec,
                )
            return lrclib_result, False
        return LyricsResult(source="none"), False

    def record_no_lyrics_cache(self, track: TrackInfo, use_cache: bool = True) -> None:
        """Persist a 24h negative cache entry once all lyrics sources confirm no match."""
        cache = self._cache if self._cache is not None else (get_shared_lyrics_cache() if use_cache else None)
        if use_cache and cache is not None and track.title:
            cache.put_miss(track.title, track.artist)

    def fetch(self, track: TrackInfo, use_cache: bool = True) -> LyricsResult:
        """Fetch lyrics via local cache -> LRCLIB -> syncedlyrics -> Shazam embedded -> lyrics.ovh."""
        cache = self._cache if self._cache is not None else (get_shared_lyrics_cache() if use_cache else None)
        if use_cache and cache is not None and track.title:
            cached = cache.get(track.title, track.artist)
            if cached is not None:
                cached_res, cached_dur = cached
                dur_mismatch = (
                    track.duration_sec is not None
                    and cached_dur is not None
                    and abs(cached_dur - track.duration_sec) > 12.0
                )
                truncated_cache = (
                    track.duration_sec is not None
                    and cached_res.is_synced
                    and not _synced_lyrics_span_ok(cached_res.synced_lines, track.duration_sec)
                )
                if not dur_mismatch and not truncated_cache:
                    if track.duration_sec is None and cached_dur is not None:
                        track.duration_sec = cached_dur
                    logger.info("Lyrics cache hit for %s (%s)", track.display_name, cached_res.source)
                    return cached_res

        def _store_and_return(res: LyricsResult) -> LyricsResult:
            if use_cache and cache is not None and (res.has_lyrics or res.instrumental):
                cache.put(
                    track.title,
                    track.artist,
                    res,
                    duration_sec=res.duration_sec or track.duration_sec,
                )
            return res

        lrclib_result = self._fetch_from_lrclib(track)
        if lrclib_result and (lrclib_result.is_synced or lrclib_result.instrumental):
            return _store_and_return(lrclib_result)

        fallback_result = self._fetch_from_syncedlyrics(track)
        if fallback_result and fallback_result.is_synced:
            return _store_and_return(fallback_result)

        # Plain-lyrics priority: LRCLIB plain -> syncedlyrics plain -> Shazam built-in -> lyrics.ovh
        if lrclib_result and lrclib_result.has_lyrics:
            return _store_and_return(lrclib_result)
        if fallback_result and fallback_result.has_lyrics:
            return _store_and_return(fallback_result)
        if (track.embedded_lyrics or "").strip():
            return _store_and_return(LyricsResult(plain_lyrics=track.embedded_lyrics.strip(), source="Shazam"))

        ovh_result = self._fetch_from_lyrics_ovh(track)
        if ovh_result and ovh_result.has_lyrics:
            return _store_and_return(ovh_result)

        # Final fallback for acoustic/cover/live variants whose cover artist has no LRCLIB entry:
        # look up the clean song title on LRCLIB (e.g. "7 Years (Acoustic)" -> "7 Years").
        cleaned_title = clean_track_title(track.title)
        if cleaned_title and cleaned_title.lower() != (track.title or "").strip().lower() and len(cleaned_title) >= 5:
            title_only = self._fetch_from_lrclib_title_only(cleaned_title, track.duration_sec)
            if title_only and title_only.has_lyrics:
                return _store_and_return(title_only)

        if use_cache and cache is not None and track.title:
            cache.put_miss(track.title, track.artist)
        return LyricsResult(source="none")

    def search_candidates(
        self,
        title: str,
        artist: str = "",
        limit: int = 12,
    ) -> list[LyricsCandidate]:
        """Search LRCLIB and return selectable candidates (synced results prioritized).

        Also searches the cleaned base title (e.g. stripping '(12" Version)' / '(2021 Remaster)')
        when the raw query returns no synced matches so users can pick synced album timings in 1 click.
        """
        raw_query = f"{artist} {title}".strip()
        if not raw_query:
            return []

        base_title = strip_instrumental_marker(title) if title else ""
        base_artist = clean_artist_name(artist) if artist else ""
        clean_query = f"{base_artist} {base_title}".strip()

        raw_items: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()

        def _append_items(items: Any) -> None:
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict):
                    continue
                key = item.get("id") or (
                    str(item.get("trackName") or "").lower(),
                    str(item.get("artistName") or "").lower(),
                    item.get("duration"),
                )
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                raw_items.append(item)

        try:
            with httpx.Client(
                base_url=LRCLIB_BASE_URL,
                headers=self._headers,
                timeout=self.timeout,
                follow_redirects=True,
            ) as client:
                resp = client.get("/search", params={"q": raw_query})
                if resp.status_code == 200:
                    _append_items(resp.json())

                has_synced = any((it.get("syncedLyrics") or "").strip() for it in raw_items)
                if clean_query and clean_query.lower() != raw_query.lower() and (
                    not has_synced or len(raw_items) < 4
                ):
                    resp2 = client.get("/search", params={"q": clean_query})
                    if resp2.status_code == 200:
                        _append_items(resp2.json())
        except Exception as exc:
            logger.warning("LRCLIB candidate search failed: %s", exc)
            return []

        candidates: list[LyricsCandidate] = []
        for item in raw_items:
            res = extract_lyrics_from_lrclib_payload(item)
            if not res.has_lyrics and not res.instrumental:
                continue
            dur = item.get("duration")
            candidates.append(
                LyricsCandidate(
                    title=str(item.get("trackName") or item.get("name") or title).strip(),
                    artist=str(item.get("artistName") or artist).strip(),
                    album=str(item.get("albumName") or "").strip(),
                    duration_sec=float(dur) if isinstance(dur, (int, float)) else None,
                    result=res,
                )
            )

        candidates.sort(key=lambda c: (0 if c.result.is_synced else 1, c.title.lower()))
        return candidates[:limit]

    def _fetch_from_lrclib(self, track: TrackInfo) -> Optional[LyricsResult]:
        if not track.title:
            return None

        cleaned_title = clean_track_title(track.title)
        cleaned_artist = clean_artist_name(track.artist)
        is_inst_track = is_instrumental_title(track.title)
        # Normalize Spanish/Portuguese collab separator ("Bizarrap y Milo j" -> "Bizarrap & Milo j")
        amp_artist = re.sub(r"\s+y\s+", " & ", cleaned_artist, flags=re.IGNORECASE)
        lead_artist = re.split(r"\s*(?:&|\by\b)\s*", cleaned_artist, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        plain_fallback: Optional[LyricsResult] = None
        short_synced_fallback: Optional[LyricsResult] = None

        def _finalize_plain(res: Optional[LyricsResult]) -> Optional[LyricsResult]:
            if res is None:
                return None
            # LRCLIB sometimes has plain vocal lyrics erroneously attached to instrumental tracks
            if is_inst_track and not res.is_synced:
                return LyricsResult(
                    synced_lines=[],
                    plain_lyrics=res.plain_lyrics,
                    source=res.source,
                    instrumental=True,
                    duration_sec=res.duration_sec,
                )
            return res

        owns_client = self._shared_lrclib_client is None
        client = (
            httpx.Client(
                base_url=LRCLIB_BASE_URL,
                headers=self._headers,
                timeout=self.timeout,
                follow_redirects=True,
            )
            if owns_client
            else self._shared_lrclib_client
        )
        try:
            assert client is not None
            # 1. Exact lookup via /api/get (prefer '&'-normalized collab first when Spanish ' y ' appears)
            attempts: list[tuple[str, str, str]] = []
            raw_candidates = (
                [
                    (cleaned_title, amp_artist, track.album),
                    (cleaned_title, amp_artist, ""),
                    (track.title, track.artist, track.album),
                    (cleaned_title, cleaned_artist, ""),
                ]
                if amp_artist != cleaned_artist
                else [
                    (track.title, track.artist, track.album),
                    (cleaned_title, cleaned_artist, ""),
                ]
            )
            for cand in raw_candidates:
                if cand[0] and cand not in attempts:
                    attempts.append(cand)

            for t_name, a_name, alb_name in attempts:
                get_params: dict[str, Any] = {
                    "track_name": t_name,
                    "artist_name": a_name,
                }
                if alb_name:
                    get_params["album_name"] = alb_name
                if track.duration_sec:
                    get_params["duration"] = int(round(track.duration_sec))

                resp = client.get("/get", params=get_params)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        result = extract_lyrics_from_lrclib_payload(data)
                        rec_dur = result.duration_sec
                        if result.instrumental:
                            if track.duration_sec is None and rec_dur is not None:
                                track.duration_sec = rec_dur
                            return result
                        if result.is_synced:
                            # Guard against LRCLIB /api/get returning an 85s teaser or truncated entry
                            # instead of the full album track; fall through to /api/search to verify!
                            suspicious_short = (
                                track.duration_sec is None
                                and rec_dur is not None
                                and rec_dur < 115.0
                            )
                            dur_off = (
                                track.duration_sec is not None
                                and rec_dur is not None
                                and abs(rec_dur - track.duration_sec) > 10.0
                            )
                            bad_span = not _synced_lyrics_span_ok(
                                result.synced_lines, track.duration_sec or rec_dur
                            )
                            if suspicious_short or dur_off or bad_span:
                                if short_synced_fallback is None:
                                    short_synced_fallback = result
                            else:
                                if track.duration_sec is None and rec_dur is not None:
                                    track.duration_sec = rec_dur
                                return result
                        if result.has_lyrics and plain_fallback is None:
                            plain_fallback = result
                            if is_inst_track:
                                return _finalize_plain(plain_fallback)

            # 2. Structured search via /api/search (deduplicated cleaned, '&', lead-artist & raw pairs)
            search_pairs: list[tuple[str, str]] = []
            for pair in (
                (cleaned_title, cleaned_artist),
                (cleaned_title, amp_artist),
                (cleaned_title, lead_artist),
                (track.title, track.artist),
            ):
                if pair[0] and pair not in search_pairs:
                    search_pairs.append(pair)
            for t_name, a_name in search_pairs:
                search_params: dict[str, Any] = {"track_name": t_name}
                if a_name:
                    search_params["artist_name"] = a_name

                search_resp = client.get("/search", params=search_params)
                if search_resp.status_code == 200:
                    candidates = search_resp.json()
                    if isinstance(candidates, list):
                        best = _pick_best_lrclib_candidate(candidates, track.duration_sec)
                        if best:
                            result = extract_lyrics_from_lrclib_payload(best)
                            if result.is_synced:
                                if track.duration_sec is None and result.duration_sec is not None:
                                    track.duration_sec = result.duration_sec
                                return result
                            if result.has_lyrics and plain_fallback is None:
                                plain_fallback = result

            if short_synced_fallback is not None:
                if track.duration_sec is None and short_synced_fallback.duration_sec is not None:
                    track.duration_sec = short_synced_fallback.duration_sec
                return short_synced_fallback

            # 3. Free-text query fallback via /api/search?q=...
            query = f"{cleaned_artist} {cleaned_title}".strip()
            if query:
                q_resp = client.get("/search", params={"q": query})
                if q_resp.status_code == 200:
                    candidates = q_resp.json()
                    if isinstance(candidates, list):
                        best = _pick_best_lrclib_candidate(candidates, track.duration_sec)
                        if best:
                            result = extract_lyrics_from_lrclib_payload(best)
                            if track.duration_sec is None and isinstance(best.get("duration"), (int, float)):
                                track.duration_sec = float(best["duration"])
                            if result.is_synced or not plain_fallback:
                                return _finalize_plain(result) if not result.is_synced else result

            return _finalize_plain(plain_fallback)

        except Exception as exc:
            logger.warning("LRCLIB lookup failed: %s", exc)
            return None
        finally:
            if owns_client and client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def _fetch_from_syncedlyrics(self, track: TrackInfo) -> Optional[LyricsResult]:
        cleaned_title = clean_track_title(track.title)
        cleaned_artist = clean_artist_name(track.artist)
        query = f"{cleaned_title} {cleaned_artist}".strip()
        if not query:
            return None

        try:
            import syncedlyrics
        except ImportError:
            logger.info("syncedlyrics package not available; skipping fallback.")
            return None

        try:
            lrc_text = syncedlyrics.search(query)
            if not lrc_text:
                return None
            synced_lines = parse_lrc(lrc_text)
            if synced_lines:
                return LyricsResult(synced_lines=synced_lines, source="syncedlyrics")
            return LyricsResult(plain_lyrics=lrc_text.strip(), source="syncedlyrics")
        except Exception as exc:
            logger.warning("syncedlyrics fallback failed: %s", exc)
            return None

    def _fetch_from_lyrics_ovh(self, track: TrackInfo) -> Optional[LyricsResult]:
        cleaned_title = clean_track_title(track.title)
        cleaned_artist = clean_artist_name(track.artist)
        if not cleaned_title or not cleaned_artist:
            return None
        url = f"{LYRICS_OVH_BASE_URL}/{quote(cleaned_artist, safe='')}/{quote(cleaned_title, safe='')}"
        try:
            with httpx.Client(
                headers=self._headers,
                timeout=min(2.5, self.timeout),
                follow_redirects=True,
            ) as client:
                resp = client.get(url)
                if resp.status_code != 200:
                    return None
                data = resp.json()
                text = str(data.get("lyrics") or "").strip() if isinstance(data, dict) else ""
                if text:
                    return LyricsResult(plain_lyrics=text, source="lyrics.ovh")
        except Exception as exc:
            logger.debug("lyrics.ovh fallback failed: %s", exc)
        return None

    def _fetch_from_lrclib_title_only(
        self,
        cleaned_title: str,
        duration_sec: Optional[float] = None,
    ) -> Optional[LyricsResult]:
        """Fallback lookup by clean track title for cover/acoustic versions missing artist entries."""
        try:
            with httpx.Client(
                base_url=LRCLIB_BASE_URL,
                headers=self._headers,
                timeout=min(5.0, self.timeout),
                follow_redirects=True,
            ) as client:
                resp = client.get("/search", params={"track_name": cleaned_title})
                if resp.status_code != 200:
                    return None
                candidates = resp.json()
                if not isinstance(candidates, list):
                    return None
                norm_target = cleaned_title.strip().lower()
                exact_title = [
                    c for c in candidates
                    if isinstance(c, dict)
                    and clean_track_title(str(c.get("trackName") or "")).lower() == norm_target
                ]
                best = _pick_best_lrclib_candidate(exact_title or candidates, duration_sec)
                if best:
                    return extract_lyrics_from_lrclib_payload(best)
        except Exception as exc:
            logger.debug("LRCLIB title-only fallback failed: %s", exc)
        return None
