"""100% free, zero-key Vocal-to-Lyrics AI fallback (local faster-whisper + Genius + LRCLIB sync).

When audio-fingerprint matching (Shazam) misses on Opus-compressed Discord voice channels
(such as Jockie Music), this module transcribes sung vocals locally on CPU via faster-whisper,
identifies the song from Genius's public lyric search (no API key or account needed), and
aligns the transcribed phrase against LRCLIB timestamps to auto-sync the live karaoke clock.
"""

from __future__ import annotations

import ctypes
import gc
import importlib.util
import logging
import math
import re
import sys
import threading
import time
import unicodedata
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import httpx
import numpy as np

from . import APP_USER_AGENT
from .history import get_app_data_dir
from .lyrics import LyricsFetcher, clean_artist_name, clean_track_title
from .models import LyricLine, LyricsResult, TrackInfo

logger = logging.getLogger(__name__)

GENIUS_MULTI_SEARCH_URL = "https://genius.com/api/search/multi"
_GENIUS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
}
_GENIUS_COOKIES = {"obuid": "e3ee67e0-7df9-4181-8324-d977c6dc9250"}

# Common Whisper hallucinations on instrumental/noisy audio
_HALLUCINATION_PHRASES = {
    "thank you",
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "subscribe",
    "like and subscribe",
    "subtitles by",
    "translated by",
    "amara org",
    "music",
    "instrumental",
    "applause",
    "you",
    "the end",
    "gracias",
    "gracias por ver",
    "suscribete",
    "musica",
}

_NON_SONG_ARTIST_MARKERS = (
    "genius translations",
    "genius romanizations",
    "genius english translations",
    "genius traducciones",
    "(author)",
    "game of thrones",
    "william shakespeare",
    "holy bible",
)

_NON_SONG_TITLE_MARKERS = (
    "(script)",
    "transcript",
    "interview",
    "chapter ",
    "chap.",
    "capítulo ",
    "capitulo ",
    "extracto",
    "act ",
    "scene ",
    "speech",
    "tracklist",
)

# Common English & Spanish stopwords that inflate naive word-overlap scores on wrong songs
_LYRIC_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "do", "for", "from",
    "have", "he", "her", "his", "i", "if", "im", "in", "is", "it", "its", "just",
    "me", "my", "no", "not", "now", "of", "oh", "on", "or", "out", "so", "that",
    "the", "they", "this", "to", "up", "was", "we", "what", "when", "with", "yeah",
    "you", "your", "youre", "dont", "cant", "wont", "ill", "ive",
    "al", "con", "como", "de", "del", "el", "ella", "en", "es", "esa", "ese",
    "eso", "esta", "este", "esto", "ha", "he", "la", "las", "le", "les", "lo",
    "los", "mas", "me", "mi", "mis", "ni", "no", "nos", "o", "para", "pero",
    "por", "que", "se", "si", "sin", "so", "su", "sus", "te", "ti", "tu", "tus",
    "un", "una", "uno", "y", "ya", "yo",
    # High-frequency Spanish conversational fillers that false-match random choruses
    "aqui", "alla", "algo", "bueno", "creo", "digo", "estaba", "entonces",
    "hacer", "hacia", "mira", "nada", "poco", "pues", "sabe", "sabes",
    "tengo", "tiene", "todo", "vamos", "vez",
}

_VARIANT_TITLE_RE = re.compile(
    r"[\(\[](?:acoustic|cover|live|remix|demo|karaoke|instrumental|tribute|stripped|"
    r"piano\s*version|sped\s*up|slowed|reverb|nightcore|edit|bootleg|version)[^\)\]]*[\)\]]|"
    r"\b(?:acoustic\s+version|live\s+version|cover|karaoke|tribute)\b",
    re.IGNORECASE,
)


def _is_variant_title(title: str) -> bool:
    """Return True if a track title looks like a cover, acoustic, live, demo, or remix."""
    return bool(_VARIANT_TITLE_RE.search(title or ""))


_MODEL_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, Any] = {}
_MODEL_ACTIVE_USERS = 0
_MODEL_UNLOAD_TIMER: Optional[threading.Timer] = None
WHISPER_IDLE_UNLOAD_SEC = 30.0


def _trim_process_working_set() -> None:
    """Hint Windows to reclaim freed pages after unloading the local Whisper model."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.kernel32.SetProcessWorkingSetSize(
            ctypes.c_void_p(-1),
            ctypes.c_size_t(-1),
            ctypes.c_size_t(-1),
        )
    except Exception:
        pass


def unload_whisper_models(reason: str = "idle") -> int:
    """Release cached local Whisper model(s) from RAM and return how many were freed."""
    global _MODEL_UNLOAD_TIMER
    with _MODEL_LOCK:
        if _MODEL_UNLOAD_TIMER is not None:
            _MODEL_UNLOAD_TIMER.cancel()
            _MODEL_UNLOAD_TIMER = None
        if _MODEL_ACTIVE_USERS > 0 or not _MODEL_CACHE:
            return 0
        freed = len(_MODEL_CACHE)
        _MODEL_CACHE.clear()
    gc.collect()
    _trim_process_working_set()
    logger.info("Unloaded %d cached Whisper model(s) (%s) to free RAM", freed, reason)
    return freed


def _schedule_whisper_unload(delay_sec: float = WHISPER_IDLE_UNLOAD_SEC) -> None:
    """Schedule automatic Whisper RAM release after ``delay_sec`` of inactivity."""
    global _MODEL_UNLOAD_TIMER
    with _MODEL_LOCK:
        if _MODEL_UNLOAD_TIMER is not None:
            _MODEL_UNLOAD_TIMER.cancel()
            _MODEL_UNLOAD_TIMER = None
        if not _MODEL_CACHE or _MODEL_ACTIVE_USERS > 0:
            return
        timer = threading.Timer(max(1.0, float(delay_sec)), unload_whisper_models, args=("idle",))
        timer.daemon = True
        timer.name = "Whisper-IdleUnload"
        _MODEL_UNLOAD_TIMER = timer
        timer.start()


@dataclass(frozen=True)
class WordToken:
    """A single transcribed word with Whisper's confidence probability."""

    word: str
    probability: float = 1.0
    start_sec: float = 0.0


@dataclass(frozen=True)
class TranscriptSegment:
    """A timestamped vocal transcription segment relative to capture start."""

    start_sec: float
    end_sec: float
    text: str
    words: tuple[WordToken, ...] = ()


def is_whisper_available() -> bool:
    """Return True if local faster-whisper is installed (zero-cost spec check, no eager DLL load)."""
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


def get_whisper_model_dir() -> Path:
    """Directory inside %LOCALAPPDATA%\\LyricsLarper\\models for local Whisper weights."""
    return get_app_data_dir() / "models"


def is_model_downloaded(model_size: str = "small") -> bool:
    """Return True if the local HuggingFace cache contains a complete Whisper model.bin."""
    root = get_whisper_model_dir()
    if not root.exists():
        return False
    size = (model_size or "small").strip().lower()
    for p in root.glob(f"*whisper*{size}*"):
        if p.is_dir() and any(p.rglob("model.bin")):
            return True
    return False


def normalize_lyrics_text(text: str) -> str:
    """Lowercase, strip accents/diacritics & punctuation, and collapse whitespace."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s']+", " ", ascii_ish.lower())
    cleaned = cleaned.replace("'", "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_hallucination(text: str) -> bool:
    norm = normalize_lyrics_text(text)
    if len(norm) < 3:
        return True
    if norm in _HALLUCINATION_PHRASES:
        return True
    words = norm.split()
    if not words:
        return True
    # Reject single word repeated over and over (e.g. "la la la la" or "oh oh oh")
    if len(words) >= 3 and len(set(words)) == 1:
        return True
    # Reject multi-word repetition loops (e.g. "I'm sorry, I'm sorry, I'm sorry..." or "1 tbc 1 tbc")
    if len(words) >= 6 and (len(set(words)) / float(len(words))) < 0.35:
        return True
    # Reject pure numeric/short-code gibberish (e.g. "1 tbc", "1 tbps")
    alpha_words = [w for w in words if any(ch.isalpha() for ch in w) and len(w) >= 2]
    if not alpha_words:
        return True
    return False


def prepare_vocal_audio(wav_path: str, target_rate: int = 16000) -> np.ndarray:
    """Load WAV, extract center-channel vocals, resample to 16kHz, and remove sub-bass rumble.

    Preserves the full 80 Hz - 8000 Hz spectrum that Whisper was trained on (keeping crisp
    vocal consonants like s/t/c intact) while removing DC bias and sub-bass mud.
    """
    with wave.open(wav_path, "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sample_width != 2 or sample_rate <= 0 or n_frames <= 0 or not raw:
        return np.zeros(0, dtype=np.float32)

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        usable = (samples.size // channels) * channels
        mono = samples[:usable].reshape(-1, channels).mean(axis=1)
    else:
        mono = samples

    # Remove DC bias
    mono = mono - float(np.mean(mono))

    # Resample to 16kHz
    if sample_rate != target_rate:
        try:
            from scipy.signal import resample_poly

            g = math.gcd(int(sample_rate), int(target_rate))
            mono = resample_poly(mono, int(target_rate) // g, int(sample_rate) // g).astype(np.float32)
        except Exception:
            step = max(1, int(round(sample_rate / float(target_rate))))
            mono = mono[::step].astype(np.float32)

    # Gentle high-pass at 80 Hz only (cuts bass-boost rumble WITHOUT losing 4.8-8 kHz consonants)
    if mono.size >= 64:
        try:
            from scipy.signal import butter, sosfiltfilt

            sos = butter(2, 80.0, btype="highpass", fs=float(target_rate), output="sos")
            mono = sosfiltfilt(sos, mono).astype(np.float32)
        except Exception:
            pass

    peak = float(np.max(np.abs(mono))) if mono.size else 0.0
    if peak > 1e-4:
        mono = np.clip(mono * (0.90 / peak), -1.0, 1.0).astype(np.float32)
    return mono


_MODEL_REPOS: dict[str, tuple[str, float]] = {
    "tiny": ("Systran/faster-whisper-tiny", 75.0),
    "base": ("Systran/faster-whisper-base", 145.0),
    "small": ("Systran/faster-whisper-small", 484.0),
}

_ALLOW_PATTERNS = [
    "config.json",
    "preprocessor_config.json",
    "model.bin",
    "tokenizer.json",
    "vocabulary.*",
]


def _make_progress_tqdm_class(
    on_progress: Optional[Callable[[float, float, float], None]],
) -> type:
    """Build a pythonw-safe tqdm subclass that forwards byte download progress to ``on_progress``."""
    from tqdm import tqdm as base_tqdm

    lock = threading.Lock()
    state = {"last_emit": 0.0, "best_frac": 0.0}

    class _ProgressTqdm(base_tqdm):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.pop("name", None)
            kwargs["disable"] = True  # Never write to stdout/stderr (pythonw.exe safe)
            self._bytes_done = float(kwargs.get("initial", 0) or 0)
            self._total_bytes = float(kwargs.get("total", 0) or 0)
            unit_str = str(kwargs.get("unit", "") or "").lower()
            super().__init__(*args, **kwargs)
            if self._total_bytes <= 0 and self.total:
                self._total_bytes = float(self.total)
            self._track_bytes = bool(
                self._total_bytes >= 100_000.0 or unit_str.startswith("b")
            )

        def update(self, n: float = 1) -> Optional[bool]:
            # Note: tqdm with disable=True skips incrementing self.n, so track bytes ourselves!
            self._bytes_done += float(n or 0)
            res = super().update(n)
            if on_progress is not None and self._track_bytes and self._total_bytes > 0:
                now = time.monotonic()
                frac = min(1.0, max(0.0, self._bytes_done / self._total_bytes))
                with lock:
                    if frac >= 1.0 or (now - state["last_emit"] >= 0.08 and frac >= state["best_frac"]):
                        state["last_emit"] = now
                        state["best_frac"] = max(state["best_frac"], frac)
                        dl_mb = self._bytes_done / (1024.0 * 1024.0)
                        tot_mb = self._total_bytes / (1024.0 * 1024.0)
                        try:
                            on_progress(frac, dl_mb, tot_mb)
                        except Exception:
                            pass
            return res

        def __delattr__(self, attr: str) -> None:
            try:
                super().__delattr__(attr)
            except AttributeError:
                if attr != "_lock":
                    raise

    return _ProgressTqdm


def download_whisper_model(
    model_size: str = "small",
    on_progress: Optional[Callable[[float, float, float], None]] = None,
) -> str:
    """Download a faster-whisper model with byte-level progress callbacks ``(0..1, dl_mb, total_mb)``."""
    import huggingface_hub

    size = (model_size or "small").strip().lower()
    if size not in _MODEL_REPOS:
        size = "small"
    repo_id, approx_mb = _MODEL_REPOS[size]

    model_dir = get_whisper_model_dir()
    model_dir.mkdir(parents=True, exist_ok=True)

    if on_progress is not None:
        try:
            on_progress(0.0, 0.0, approx_mb)
        except Exception:
            pass

    tqdm_cls = _make_progress_tqdm_class(on_progress)
    local_path = huggingface_hub.snapshot_download(
        repo_id,
        allow_patterns=_ALLOW_PATTERNS,
        cache_dir=str(model_dir),
        tqdm_class=tqdm_cls,
    )
    if on_progress is not None:
        try:
            on_progress(1.0, approx_mb, approx_mb)
        except Exception:
            pass
    return str(local_path)


def _get_whisper_model(
    model_size: str = "small",
    on_stage: Optional[Callable[[str], None]] = None,
    on_download_progress: Optional[Callable[[float, float, float], None]] = None,
) -> Any:
    """Lazily load and cache a local CPU int8 faster-whisper model (with download progress)."""
    size = (model_size or "small").strip().lower()
    if size not in ("tiny", "base", "small"):
        size = "small"

    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(size)
        if cached is not None:
            return cached

        from faster_whisper import WhisperModel

        model_dir = get_whisper_model_dir()
        model_dir.mkdir(parents=True, exist_ok=True)

        # Fast offline load when already cached locally (skips unnecessary HF network roundtrip)
        if is_model_downloaded(size):
            try:
                logger.info("Loading cached faster-whisper model '%s' (int8 CPU) from %s", size, model_dir)
                model = WhisperModel(
                    size,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=4,
                    download_root=str(model_dir),
                    local_files_only=True,
                )
                _MODEL_CACHE[size] = model
                return model
            except Exception as exc:
                logger.info("Cached Whisper model load failed (%s); re-downloading '%s'", exc, size)

        if on_stage is not None:
            on_stage(f"Downloading free local AI ({size}, one-time)...")
        logger.info("Downloading faster-whisper model '%s' into %s", size, model_dir)
        try:
            local_path = download_whisper_model(size, on_progress=on_download_progress)
        finally:
            if on_download_progress is not None:
                try:
                    on_download_progress(-1.0, 0.0, 0.0)  # Signal UI to hide download bar
                except Exception:
                    pass

        model = WhisperModel(
            local_path,
            device="cpu",
            compute_type="int8",
            cpu_threads=4,
            local_files_only=True,
        )
        _MODEL_CACHE[size] = model
        return model


def transcribe_vocals(
    wav_path: str,
    model_size: str = "small",
    cancel_event: Optional[threading.Event] = None,
    on_stage: Optional[Callable[[str], None]] = None,
    on_download_progress: Optional[Callable[[float, float, float], None]] = None,
) -> list[TranscriptSegment]:
    """Transcribe sung lyrics from ``wav_path`` locally using faster-whisper."""
    if not is_whisper_available():
        logger.debug("faster-whisper is not installed; skipping vocal fallback")
        return []
    if cancel_event is not None and cancel_event.is_set():
        return []

    audio_16k = prepare_vocal_audio(wav_path, target_rate=16000)
    if audio_16k.size < 8000:  # < 0.5s
        return []

    global _MODEL_ACTIVE_USERS, _MODEL_UNLOAD_TIMER
    with _MODEL_LOCK:
        _MODEL_ACTIVE_USERS += 1
        if _MODEL_UNLOAD_TIMER is not None:
            _MODEL_UNLOAD_TIMER.cancel()
            _MODEL_UNLOAD_TIMER = None

    try:
        model = _get_whisper_model(
            model_size=model_size,
            on_stage=on_stage,
            on_download_progress=on_download_progress,
        )
        if cancel_event is not None and cancel_event.is_set():
            return []

        if on_stage is not None:
            on_stage("Listening to vocals (free local AI)...")

        clip_duration = audio_16k.size / 16000.0
        segments_iter, info = model.transcribe(
            audio_16k,
            beam_size=5,
            vad_filter=False,  # Crucial: Silero VAD filters out singing with backing music
            word_timestamps=True,  # Gives per-word confidence so misheard words can be dropped!
            condition_on_previous_text=False,
            no_speech_threshold=0.80,
            compression_ratio_threshold=2.0,
            log_prob_threshold=None,  # Singing over music often has avg_logprob around -1.0 to -1.4
            repetition_penalty=1.15,
            temperature=0.0,
        )

        lang = str(getattr(info, "language", "?") or "?")
        lang_prob = float(getattr(info, "language_probability", 0.0) or 0.0)
        if lang_prob < 0.40:
            logger.info(
                "Vocal AI skipped low-confidence audio (lang=%s, prob=%.2f < 0.40)",
                lang,
                lang_prob,
            )
            return []

        out: list[TranscriptSegment] = []
        seen_texts: set[str] = set()
        for seg in segments_iter:
            if cancel_event is not None and cancel_event.is_set():
                return []
            start = max(0.0, float(getattr(seg, "start", 0.0) or 0.0))
            if start > clip_duration + 0.5:
                break
            text = str(getattr(seg, "text", "") or "").strip()
            no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            avg_logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
            if no_speech > 0.85 or avg_logprob < -1.65 or _is_hallucination(text):
                continue
            norm_seg = normalize_lyrics_text(text)
            # Skip identical back-to-back looping segments (e.g. "1 tbc" every 2s)
            if norm_seg in seen_texts and len(norm_seg.split()) <= 3:
                continue
            seen_texts.add(norm_seg)

            raw_words = getattr(seg, "words", None) or []
            word_tokens: list[WordToken] = []
            for w in raw_words:
                w_text = str(getattr(w, "word", "") or "").strip()
                if not w_text:
                    continue
                w_prob = float(getattr(w, "probability", 1.0) or 0.0)
                w_start = max(0.0, float(getattr(w, "start", start) or start))
                word_tokens.append(WordToken(word=w_text, probability=w_prob, start_sec=w_start))

            end = min(clip_duration, max(start, float(getattr(seg, "end", start) or start)))
            out.append(
                TranscriptSegment(
                    start_sec=start,
                    end_sec=end,
                    text=text,
                    words=tuple(word_tokens),
                )
            )

        logger.info(
            "Vocal AI transcribed (%s, prob=%.2f): %s",
            lang,
            lang_prob,
            " | ".join(f"[{s.start_sec:.1f}s] {s.text}" for s in out) or "(none)",
        )
        return out
    finally:
        with _MODEL_LOCK:
            _MODEL_ACTIVE_USERS = max(0, _MODEL_ACTIVE_USERS - 1)
        _schedule_whisper_unload()


def parse_genius_search_response(
    payload: dict[str, Any],
    prefer_song_section: bool = False,
) -> list[TrackInfo]:
    """Extract deduplicated TrackInfo candidates from Genius /api/search/multi JSON.

    Candidates are ranked so original/popular studio tracks (higher Genius ``pageviews``,
    without cover/acoustic/remix suffixes) are evaluated before obscure covers.
    """
    return [item[0] for item in _parse_genius_hits_with_stats(payload, prefer_song_section)]


def _parse_genius_hits_with_stats(
    payload: dict[str, Any],
    prefer_song_section: bool = False,
) -> list[tuple[TrackInfo, int]]:
    """Return ``(TrackInfo, genius_pageviews)`` tuples ranked by relevance & popularity."""
    if not isinstance(payload, dict):
        return []
    resp = payload.get("response")
    if not isinstance(resp, dict):
        return []
    sections = resp.get("sections") or []
    if not isinstance(sections, list):
        return []

    ordered_types = ("top_hit", "song", "lyric") if prefer_song_section else ("lyric", "song", "top_hit")
    sections_by_type: dict[str, list[dict[str, Any]]] = {}
    for sec in sections:
        if isinstance(sec, dict) and isinstance(sec.get("hits"), list):
            sec_type = str(sec.get("type") or "").lower()
            sections_by_type.setdefault(sec_type, []).extend(sec["hits"])

    raw_candidates: list[tuple[int, int, int, TrackInfo, int]] = []
    seen: set[tuple[str, str]] = set()
    order_idx = 0

    for sec_rank, sec_type in enumerate(ordered_types):
        for hit in sections_by_type.get(sec_type, []):
            if not isinstance(hit, dict):
                continue
            hit_type = str(hit.get("type") or "").lower()
            if sec_type == "top_hit" and hit_type not in ("song", "lyric", ""):
                continue
            res = hit.get("result")
            if not isinstance(res, dict):
                continue

            title = str(res.get("title") or "").strip()
            artist = str(res.get("artist_names") or "").strip()
            if not artist and isinstance(res.get("primary_artist"), dict):
                artist = str(res["primary_artist"].get("name") or "").strip()
            if not title or not artist:
                continue

            low_artist = artist.lower()
            low_title = title.lower()
            if any(marker in low_artist for marker in _NON_SONG_ARTIST_MARKERS):
                continue
            if any(marker in low_title for marker in _NON_SONG_TITLE_MARKERS):
                continue

            key = (clean_track_title(title).lower(), clean_artist_name(artist).lower())
            if key in seen:
                continue
            seen.add(key)

            stats = res.get("stats")
            pageviews = 0
            if isinstance(stats, dict) and stats.get("pageviews") is not None:
                try:
                    pageviews = int(stats["pageviews"])
                except (TypeError, ValueError):
                    pageviews = 0

            cover_url = str(
                res.get("song_art_image_url")
                or res.get("song_art_image_thumbnail_url")
                or res.get("header_image_url")
                or ""
            ).strip()
            share_url = str(res.get("url") or "").strip()

            track = TrackInfo(
                title=title,
                artist=artist,
                album="",
                cover_art_url=cover_url,
                share_url=share_url,
                match_offset=0.0,
                provider="Vocal AI",
            )
            variant_penalty = 1 if _is_variant_title(title) else 0
            raw_candidates.append((sec_rank, variant_penalty, -pageviews, track, order_idx))
            order_idx += 1

    # Prefer primary section, non-cover/non-variant titles, and higher Genius pageviews
    raw_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[4]))
    return [(item[3], -item[2]) for item in raw_candidates]


def _search_genius_with_stats(
    query: str,
    prefer_song_section: bool = False,
    timeout_sec: float = 8.0,
) -> list[tuple[TrackInfo, int]]:
    cleaned = re.sub(r"[^\w\s'áéíóúüñÁÉÍÓÚÜÑ-]+", " ", (query or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) < 2:
        return []
    try:
        with httpx.Client(
            timeout=timeout_sec,
            headers=_GENIUS_HEADERS,
            cookies=_GENIUS_COOKIES,
            follow_redirects=True,
        ) as client:
            resp = client.get(GENIUS_MULTI_SEARCH_URL, params={"per_page": 5, "q": cleaned})
            if resp.status_code != 200:
                logger.info("Genius lyric search returned HTTP %d", resp.status_code)
                return []
            payload = resp.json()
        return _parse_genius_hits_with_stats(payload, prefer_song_section=prefer_song_section)
    except Exception as exc:
        logger.warning("Genius lyric search failed: %s", exc)
        return []


def search_genius_by_lyrics(
    query: str,
    timeout_sec: float = 8.0,
) -> list[TrackInfo]:
    """Query Genius's free public multi-search endpoint with a lyric snippet (no API key)."""
    if len((query or "").strip()) < 6:
        return []
    return [t for t, _ in _search_genius_with_stats(query, prefer_song_section=False, timeout_sec=timeout_sec)]


def _text_similarity(query_norm: str, target_norm: str) -> float:
    """Compute a strict sequence + content-word similarity score in [0.0, 1.0].

    Ignores high-frequency English/Spanish stopwords so unrelated songs sharing common
    filler words ('que', 'de', 'the', 'you') cannot score high.
    """
    if not query_norm or not target_norm:
        return 0.0
    seq_ratio = SequenceMatcher(None, query_norm, target_norm).ratio()
    q_content = [w for w in query_norm.split() if len(w) >= 3 and w not in _LYRIC_STOPWORDS]
    t_content = {w for w in target_norm.split() if len(w) >= 3 and w not in _LYRIC_STOPWORDS}
    if not q_content or not t_content:
        # Only stopwords -> cap strictly below verification threshold so generic speech can't false-match
        return min(0.45, seq_ratio * 0.55)

    # Allow close phonetic/spelling word matches (e.g., 'vivir' vs 'vivia', ratio >= 0.78)
    matched = 0.0
    for qw in q_content:
        if qw in t_content:
            matched += 1.0
        else:
            best_w = max((SequenceMatcher(None, qw, tw).ratio() for tw in t_content), default=0.0)
            if best_w >= 0.78:
                matched += best_w * 0.85

    content_recall = matched / float(len(q_content))
    # Short/generic phrases with < 2 distinct content words (e.g. "que lo que hacia es")
    # must never clear the 0.56 verification threshold on their own.
    if len(set(q_content)) < 2:
        return min(0.48, (0.55 * seq_ratio + 0.45 * content_recall) * 0.65)
    # Require both ordered phrase similarity AND content-word overlap
    if seq_ratio < 0.42:
        return min(seq_ratio, content_recall) * 0.75
    return 0.55 * seq_ratio + 0.45 * content_recall


def align_transcript_to_lrc(
    segments: Sequence[TranscriptSegment],
    synced_lines: Sequence[LyricLine],
) -> tuple[float, float]:
    """Match transcribed vocal segments against synced LRC lines to compute ``match_offset``.

    Returns ``(best_score, match_offset_sec)`` where ``match_offset_sec`` is the song's
    playback timestamp at ``capture_started_at`` (sample time 0.0).
    """
    if not segments or not synced_lines:
        return (0.0, 0.0)

    # Filter out blank/instrumental placeholder LRC lines
    valid_lines = [
        (line.time_sec, normalize_lyrics_text(line.text))
        for line in synced_lines
        if normalize_lyrics_text(line.text)
    ]
    if not valid_lines:
        return (0.0, 0.0)

    # Build probe phrases: (normalized_text, start_sec_in_clip)
    probes: list[tuple[str, float]] = []
    full_norm = normalize_lyrics_text(" ".join(s.text for s in segments))
    if full_norm:
        probes.append((full_norm, segments[0].start_sec))
    longest = max(segments, key=lambda s: len(normalize_lyrics_text(s.text)))
    longest_norm = normalize_lyrics_text(longest.text)
    if longest_norm and longest_norm != full_norm and len(longest_norm.split()) >= 3:
        probes.append((longest_norm, longest.start_sec))

    best_score = 0.0
    best_offset = 0.0
    n = len(valid_lines)

    for probe_norm, seg_start in probes:
        for win_size in (1, 2, 3):
            for i in range(0, n - win_size + 1):
                window_text = " ".join(valid_lines[j][1] for j in range(i, i + win_size))
                score = _text_similarity(probe_norm, window_text)
                if score > best_score:
                    best_score = score
                    best_offset = max(0.0, valid_lines[i][0] - seg_start)

    return (round(best_score, 4), round(best_offset, 3))


def _score_against_plain_lyrics(transcript_norm: str, plain_lyrics: str) -> float:
    """Compute best sliding-window match score against plain (unsynced) lyrics."""
    lines = [normalize_lyrics_text(ln) for ln in (plain_lyrics or "").splitlines() if normalize_lyrics_text(ln)]
    if not lines or not transcript_norm:
        return 0.0
    best = 0.0
    n = len(lines)
    for win_size in (1, 2, 3):
        for i in range(0, n - win_size + 1):
            window = " ".join(lines[i : i + win_size])
            score = _text_similarity(transcript_norm, window)
            if score > best:
                best = score
    return best


def _build_search_queries(segments: Sequence[TranscriptSegment]) -> list[str]:
    """Build fault-tolerant Genius lyric queries so one misheard word doesn't break search.

    Genius uses strict AND-matching across query terms, so a single misheard word
    (e.g. 'fake' instead of 'pretty') returns 0 songs. By building:
      1. High-confidence words only (dropping low-probability Whisper guesses)
      2. Cleanest individual segment (or full phrase up to 10 words)
      3. Top content-words-only query (distinctive non-stopword anchors)
    we reliably surface the real song even when 1-2 words were misheard over music.
    """
    queries: list[str] = []

    def _add(q: str) -> None:
        cleaned = re.sub(r"\s+", " ", q).strip()
        if len(cleaned.split()) >= 3 and cleaned.lower() not in (x.lower() for x in queries):
            queries.append(cleaned)

    all_word_tokens: list[WordToken] = [w for seg in segments for w in seg.words]

    # 1. High-confidence words from Whisper word_timestamps (drops uncertain guesses!)
    if len(all_word_tokens) >= 4:
        # Take words from the strongest segment first if multiple segments exist
        best_seg = max(
            segments,
            key=lambda s: (
                sum(w.probability for w in s.words) / max(1, len(s.words))
                if s.words
                else 0.5
            )
            * min(len(s.text.split()), 10),
        )
        seg_tokens = list(best_seg.words) if best_seg.words else all_word_tokens
        confident = [w.word for w in seg_tokens if w.probability >= 0.50]
        if len(confident) >= 4:
            _add(" ".join(confident[:10]))

        # Also try top-confidence content words across the clip (e.g. "scared girls conversations")
        ranked_content = [
            (idx, w)
            for idx, w in enumerate(all_word_tokens)
            if len(normalize_lyrics_text(w.word)) >= 3
            and normalize_lyrics_text(w.word) not in _LYRIC_STOPWORDS
        ]
        if len(ranked_content) >= 3:
            # Keep the top 5 highest-confidence content words in their original sung order
            top_content = sorted(ranked_content, key=lambda pair: pair[1].probability, reverse=True)[:5]
            top_content.sort(key=lambda pair: pair[0])
            _add(" ".join(pair[1].word for pair in top_content))

    # 2. Longest individual segment (up to 10 words — shorter = higher Genius recall)
    if segments:
        longest = max(segments, key=lambda s: len(s.text.split()))
        l_words = longest.text.split()
        if len(l_words) >= 3:
            _add(" ".join(l_words[:10]))

    # 3. Full transcript (first 12 words)
    full_words = " ".join(s.text for s in segments).split()
    if len(full_words) >= 3:
        _add(" ".join(full_words[:12]))

    # 4. Pure content-words fallback (when word_timestamps weren't present)
    content_words = [
        w
        for w in full_words
        if len(normalize_lyrics_text(w)) >= 4 and normalize_lyrics_text(w) not in _LYRIC_STOPWORDS
    ]
    if len(content_words) >= 3:
        _add(" ".join(content_words[:5]))

    return queries[:4]


def _promote_canonical_original(
    matched_track: TrackInfo,
    matched_pageviews: int,
    matched_score: float,
    matched_lyrics: Optional[LyricsResult],
    segments: Sequence[TranscriptSegment],
    full_norm: str,
    fetcher: LyricsFetcher,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[TrackInfo, Optional[LyricsResult]]:
    """If a cover/acoustic/less-known version matched, promote the canonical original song.

    For example, if Genius's lyric search returned ``Jasmine Thompson - 7 Years`` (cover,
    ~80k views), searching Genius by title ``7 Years`` finds ``Lukas Graham - 7 Years``
    (5.4M views), verifies its LRCLIB synced lyrics against the same vocal clip, and
    returns the original artist, cover art, and exact synced timing.
    """
    base_title = clean_track_title(matched_track.title)
    if not base_title or len(base_title) < 3:
        return (matched_track, matched_lyrics)
    # Already a huge canonical hit and not a cover/acoustic variant -> keep as-is
    if matched_pageviews >= 500_000 and not _is_variant_title(matched_track.title):
        return (matched_track, matched_lyrics)

    if cancel_event is not None and cancel_event.is_set():
        return (matched_track, matched_lyrics)

    title_hits = _search_genius_with_stats(base_title, prefer_song_section=True, timeout_sec=5.0)
    norm_base = normalize_lyrics_text(base_title)

    for cand, pv in title_hits[:4]:
        if cancel_event is not None and cancel_event.is_set():
            break
        if _is_variant_title(cand.title):
            continue
        if normalize_lyrics_text(clean_track_title(cand.title)) != norm_base:
            continue
        if clean_artist_name(cand.artist).lower() == clean_artist_name(matched_track.artist).lower():
            continue
        # Must be substantially more famous (canonical original) than the cover hit
        if pv < max(50_000, matched_pageviews * 3):
            continue

        orig_lyrics = fetcher._fetch_from_lrclib(cand)
        if orig_lyrics is None or not orig_lyrics.has_lyrics:
            continue

        if orig_lyrics.is_synced:
            orig_score, orig_offset = align_transcript_to_lrc(segments, orig_lyrics.synced_lines)
        else:
            orig_score = _score_against_plain_lyrics(full_norm, orig_lyrics.plain_lyrics)
            orig_offset = 0.0

        if orig_score >= max(0.56, matched_score - 0.08):
            cand.match_offset = orig_offset
            logger.info(
                "Vocal AI promoted canonical original: %s (%d views, score=%.2f) over %s (%d views, score=%.2f)",
                cand.display_name,
                pv,
                orig_score,
                matched_track.display_name,
                matched_pageviews,
                matched_score,
            )
            return (cand, orig_lyrics)

    return (matched_track, matched_lyrics)


def identify_by_vocals(
    wav_path: str,
    model_size: str = "small",
    cancel_event: Optional[threading.Event] = None,
    on_stage: Optional[Callable[[str], None]] = None,
    on_download_progress: Optional[Callable[[float, float, float], None]] = None,
) -> tuple[Optional[TrackInfo], Optional[LyricsResult]]:
    """Identify a song from sung vocals (free local Whisper + Genius + LRCLIB alignment).

    Returns ``(TrackInfo, pre_fetched_LyricsResult)`` on match, else ``(None, None)``.
    """
    segments = transcribe_vocals(
        wav_path,
        model_size=model_size,
        cancel_event=cancel_event,
        on_stage=on_stage,
        on_download_progress=on_download_progress,
    )
    if not segments or (cancel_event is not None and cancel_event.is_set()):
        return (None, None)

    full_norm = normalize_lyrics_text(" ".join(s.text for s in segments))
    if len(full_norm.split()) < 3:
        logger.info("Vocal AI transcript too short (%d words) to search reliably", len(full_norm.split()))
        return (None, None)

    if on_stage is not None:
        on_stage("Matching lyrics (Genius + LRCLIB)...")

    queries = _build_search_queries(segments)
    seen_keys: set[tuple[str, str]] = set()
    best_track: Optional[TrackInfo] = None
    best_lyrics: Optional[LyricsResult] = None
    best_score: float = -1.0
    best_pageviews: int = 0

    def _verify_candidate(
        fetcher_obj: LyricsFetcher,
        cand: TrackInfo,
        pv: int,
    ) -> tuple[TrackInfo, int, Optional[LyricsResult], float, float]:
        if cancel_event is not None and cancel_event.is_set():
            return (cand, pv, None, 0.0, 0.0)
        lyrics = fetcher_obj._fetch_from_lrclib(cand)
        if lyrics is None:
            return (cand, pv, None, 0.0, 0.0)
        if lyrics.is_synced:
            score, offset = align_transcript_to_lrc(segments, lyrics.synced_lines)
        elif lyrics.has_lyrics:
            score = _score_against_plain_lyrics(full_norm, lyrics.plain_lyrics)
            offset = 0.0
        else:
            score, offset = 0.0, 0.0
        return (cand, pv, lyrics, score, offset)

    # Query Genius progressively (best high-confidence query first) and verify each batch
    # concurrently against LRCLIB over a shared HTTP connection pool!
    checked_count = 0
    with LyricsFetcher(timeout=5.0) as fetcher:
        for q in queries:
            if cancel_event is not None and cancel_event.is_set():
                return (None, None)
            hits_with_stats = _search_genius_with_stats(q, prefer_song_section=False)
            batch: list[tuple[TrackInfo, int]] = []
            for cand, pv in hits_with_stats:
                k = (clean_track_title(cand.title).lower(), clean_artist_name(cand.artist).lower())
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                checked_count += 1
                if checked_count > 8:
                    break
                batch.append((cand, pv))

            if batch:
                max_workers = min(2, len(batch))
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = [pool.submit(_verify_candidate, fetcher, cand, pv) for cand, pv in batch]
                    for fut in as_completed(futures):
                        if cancel_event is not None and cancel_event.is_set():
                            return (None, None)
                        try:
                            cand, pv, lyrics, score, offset = fut.result()
                        except Exception:
                            continue
                        if lyrics is None:
                            continue
                        logger.info(
                            "Vocal AI candidate: %s (views=%d) | score=%.2f offset=%.2fs synced=%s",
                            cand.display_name,
                            pv,
                            score,
                            offset,
                            lyrics.is_synced,
                        )
                        is_better = (score > best_score + 0.03) or (
                            abs(score - best_score) <= 0.03 and pv > best_pageviews
                        )
                        if is_better:
                            best_score = score
                            best_pageviews = pv
                            cand.match_offset = offset if score >= 0.56 else 0.0
                            best_track = cand
                            best_lyrics = lyrics if lyrics.has_lyrics else None

            if best_score >= 0.70 and best_pageviews >= 200_000 and best_lyrics is not None and best_lyrics.is_synced:
                break
            if checked_count >= 8:
                break

        # Strict verification threshold: NEVER return a random unverified wrong song!
        if best_track is not None and best_score >= 0.56:
            best_track, best_lyrics = _promote_canonical_original(
                matched_track=best_track,
                matched_pageviews=best_pageviews,
                matched_score=best_score,
                matched_lyrics=best_lyrics,
                segments=segments,
                full_norm=full_norm,
                fetcher=fetcher,
                cancel_event=cancel_event,
            )
            logger.info(
                "Vocal AI verified match: %s (score=%.2f, auto-sync offset=%.2fs)",
                best_track.display_name,
                best_score,
                best_track.match_offset,
            )
            return (best_track, best_lyrics)

    logger.info(
        "Vocal AI rejected low-confidence candidates (best_score=%.2f < 0.56, queries=%s)",
        max(0.0, best_score),
        queries,
    )
    return (None, None)
