"""Audio recognition: free Shazam (primary) + free local Vocal-to-Lyrics AI fallback."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from . import APP_USER_AGENT
from .audio import cleanup_wav_file, create_side_channel_wav
from .models import LyricsResult, TrackInfo
from .vocal_fallback import identify_by_vocals, is_whisper_available

logger = logging.getLogger(__name__)

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

# Obscure cover/acoustic/medley titles that Shazam frequently false-matches on Discord Opus audio
# with noticeable time-skew (> 0.004). Clean studio playback has timeskew < 0.001.
_SUSPECT_VARIANT_RE = re.compile(
    r"[\(\[](?:acoustic|cover|karaoke|tribute|instrumental|medley|piano\s*version|stripped)[^\)\]]*[\)\]]|"
    r"\b(?:medley|karaoke|tribute)\b",
    re.IGNORECASE,
)


class ShazamRateLimitError(RuntimeError):
    """Raised when Shazam returns HTTP 429 Too Many Requests."""


_SHAZAM_COOLDOWN_UNTIL: float = 0.0
_SHAZAM_NEXT_ALLOWED_AT: float = 0.0
_SHAZAM_RECENT_CALLS: list[float] = []


def record_shazam_call() -> None:
    """Record a Shazam API request timestamp for sliding-window budget control."""
    now = time.monotonic()
    _SHAZAM_RECENT_CALLS.append(now)
    cutoff = now - 35.0
    while _SHAZAM_RECENT_CALLS and _SHAZAM_RECENT_CALLS[0] < cutoff:
        _SHAZAM_RECENT_CALLS.pop(0)


def should_skip_early_shazam_probe() -> bool:
    """Skip the 4s early-exit probe when we already made >=2 Shazam calls in the last 35s.

    Prevents rapid manual retries from burning Shazam's per-minute IP budget (4 calls in 25s).
    """
    if is_shazam_rate_limited():
        return True
    now = time.monotonic()
    recent = [ts for ts in _SHAZAM_RECENT_CALLS if ts >= now - 35.0]
    return len(recent) >= 2


def record_shazam_rate_limit(cooldown_sec: float = 25.0) -> None:
    """Pause further Shazam HTTP calls briefly after HTTP 429 so the IP quota recovers."""
    global _SHAZAM_COOLDOWN_UNTIL
    _SHAZAM_COOLDOWN_UNTIL = max(_SHAZAM_COOLDOWN_UNTIL, time.monotonic() + float(cooldown_sec))


def record_shazam_retry_delay(retry_ms: int) -> None:
    """Honor Shazam's ``retryms`` spacing (default >=5.2s) so Stage 2 never triggers 429."""
    global _SHAZAM_NEXT_ALLOWED_AT
    delay_sec = max(5.2, min(12.0, float(retry_ms) / 1000.0 + 0.3))
    _SHAZAM_NEXT_ALLOWED_AT = max(_SHAZAM_NEXT_ALLOWED_AT, time.monotonic() + delay_sec)


def shazam_retry_wait_remaining() -> float:
    """Return seconds to wait before the next Shazam call to honor ``retryms``."""
    return max(0.0, _SHAZAM_NEXT_ALLOWED_AT - time.monotonic())


def shazam_cooldown_remaining() -> float:
    """Return remaining seconds in Shazam 429 cooldown (0.0 if ready)."""
    return max(0.0, _SHAZAM_COOLDOWN_UNTIL - time.monotonic())


def is_shazam_rate_limited() -> bool:
    """Return True if Shazam recently returned HTTP 429 and is cooling down."""
    return shazam_cooldown_remaining() > 0.0


def reset_shazam_cooldown() -> None:
    """Clear Shazam cooldown, retry spacing, and recent call history (mainly for unit tests)."""
    global _SHAZAM_COOLDOWN_UNTIL, _SHAZAM_NEXT_ALLOWED_AT
    _SHAZAM_COOLDOWN_UNTIL = 0.0
    _SHAZAM_NEXT_ALLOWED_AT = 0.0
    _SHAZAM_RECENT_CALLS.clear()


@dataclass
class RecognitionConfig:
    """Configuration for song recognition and the free offline Vocal AI fallback."""

    vocal_fallback_enabled: bool = True
    vocal_model_size: str = "small"  # "tiny", "base", "small"

    @property
    def can_use_vocal_fallback(self) -> bool:
        return bool(self.vocal_fallback_enabled) and is_whisper_available()

    @classmethod
    def from_settings(cls, settings: Any) -> "RecognitionConfig":
        """Build a RecognitionConfig from an AppSettings instance."""
        return cls(
            vocal_fallback_enabled=bool(getattr(settings, "vocal_fallback_enabled", True)),
            vocal_model_size=str(getattr(settings, "vocal_model_size", "small") or "small"),
        )


def _extract_album(track_data: dict[str, Any]) -> str:
    sections = track_data.get("sections") or []
    for section in sections:
        if not isinstance(section, dict):
            continue
        metadata = section.get("metadata") or []
        for item in metadata:
            if not isinstance(item, dict):
                continue
            if str(item.get("title", "")).strip().lower() == "album":
                return str(item.get("text", "")).strip()
    return ""


def _extract_shazam_lyrics(track_data: dict[str, Any]) -> str:
    """Extract built-in plain lyrics returned inside Shazam's track['sections'], if present."""
    sections = track_data.get("sections") or []
    for section in sections:
        if not isinstance(section, dict):
            continue
        if str(section.get("type", "")).strip().upper() == "LYRICS":
            lines = section.get("text")
            if isinstance(lines, list) and lines:
                text = "\n".join(str(line) for line in lines).strip()
                if text:
                    return text
    return ""


def parse_shazam_response(response: dict[str, Any]) -> Optional[TrackInfo]:
    """Extract normalized TrackInfo and match_offset from a shazamio response dict."""
    if not isinstance(response, dict):
        return None

    track = response.get("track")
    if not isinstance(track, dict):
        return None

    title = str(track.get("title") or "").strip()
    artist = str(track.get("subtitle") or "").strip()
    if not title and not artist:
        return None

    matches = response.get("matches") or []
    match_offset = 0.0
    if isinstance(matches, list) and matches and isinstance(matches[0], dict):
        try:
            match_offset = float(matches[0].get("offset", 0.0))
        except (TypeError, ValueError):
            match_offset = 0.0

    images = track.get("images") or {}
    cover_art_url = ""
    if isinstance(images, dict):
        cover_art_url = str(images.get("coverart") or images.get("coverarthq") or "").strip()

    share = track.get("share") or {}
    share_url = str(
        track.get("url")
        or (share.get("href") if isinstance(share, dict) else "")
        or ""
    ).strip()

    album = _extract_album(track)
    embedded_lyrics = _extract_shazam_lyrics(track)

    return TrackInfo(
        title=title,
        artist=artist,
        album=album,
        cover_art_url=cover_art_url,
        share_url=share_url,
        match_offset=match_offset,
        provider="Shazam",
        embedded_lyrics=embedded_lyrics,
    )


async def recognize_wav_async(
    wav_path: str,
    cancel_event: Optional[threading.Event] = None,
    timeout_sec: float = 9.0,
) -> Optional[TrackInfo]:
    """Identify a song from a WAV file path using shazamio.

    Uses a short retry policy (never hanging 60s on HTTP 429) and honors
    ``cancel_event`` within ~100ms.
    """
    from aiohttp_retry import ExponentialRetry
    from shazamio import Shazam
    from shazamio.client import HTTPClient

    fast_client = HTTPClient(
        retry_options=ExponentialRetry(
            attempts=2,
            start_timeout=0.5,
            max_timeout=1.5,
            statuses={500, 502, 503, 504},
        )
    )
    shazam = Shazam(http_client=fast_client)
    task: Optional[asyncio.Task[dict[str, Any]]] = None
    try:
        record_shazam_call()
        task = asyncio.create_task(shazam.recognize(wav_path))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(2.0, float(timeout_sec))

        while not task.done():
            if cancel_event is not None and cancel_event.is_set():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                logger.info("Shazam recognition cancelled by user")
                return None

            remaining = deadline - loop.time()
            if remaining <= 0:
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                logger.warning("Shazam recognition timed out after %.1fs", timeout_sec)
                return None

            await asyncio.wait({task}, timeout=min(0.1, remaining))

        response = task.result()
        matches = response.get("matches", []) if isinstance(response, dict) else []
        track = parse_shazam_response(response)
        if track is not None:
            tskew = 0.0
            fskew = 0.0
            if isinstance(matches, list) and matches and isinstance(matches[0], dict):
                try:
                    tskew = abs(float(matches[0].get("timeskew", 0.0) or 0.0))
                    fskew = abs(float(matches[0].get("frequencyskew", 0.0) or 0.0))
                except (TypeError, ValueError):
                    tskew, fskew = 0.0, 0.0
            # Reject extreme skew false-positives (common on distorted voice channels),
            # and apply a tighter skew check (0.004) for obscure acoustic/cover/medley matches
            # which Shazam often false-hits on Discord Opus audio instead of the studio original.
            is_suspect_variant = bool(_SUSPECT_VARIANT_RE.search(track.title or ""))
            max_allowed_skew = 0.004 if is_suspect_variant else 0.04
            if tskew > max_allowed_skew or fskew > 0.04:
                logger.info(
                    "Shazam rejected skewed false match: %s (timeskew=%.4f > %.4f, freqskew=%.4f)",
                    track.display_name,
                    tskew,
                    max_allowed_skew,
                    fskew,
                )
                return None
            logger.info(
                "Shazam matched: %s (offset=%.2fs, timeskew=%.4f, freqskew=%.4f)",
                track.display_name,
                track.match_offset,
                tskew,
                fskew,
            )
        else:
            retryms = response.get("retryms") if isinstance(response, dict) else None
            try:
                record_shazam_retry_delay(int(retryms or 5000))
            except (TypeError, ValueError):
                record_shazam_retry_delay(5000)
            logger.info(
                "Shazam returned no match (matches=%d, retryms=%s)",
                len(matches) if isinstance(matches, list) else 0,
                retryms,
            )
        return track
    except asyncio.CancelledError:
        return None
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "429" in low or "rate limit" in low or "too many requests" in low:
            record_shazam_rate_limit(25.0)
            logger.warning("Shazam rate-limited (cooling down 25s): %s", exc)
            raise ShazamRateLimitError("Shazam rate-limited — cooling down ~25s (using Vocal AI)") from exc
        logger.warning("Shazam recognition failed: %s", exc)
        return None
    finally:
        try:
            await fast_client.close()
        except Exception:
            pass
        close_fn = getattr(shazam, "close", None)
        if callable(close_fn):
            try:
                maybe_coro = close_fn()
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro
            except Exception:
                pass


def recognize_wav(
    wav_path: str,
    cancel_event: Optional[threading.Event] = None,
    timeout_sec: float = 9.0,
) -> Optional[TrackInfo]:
    """Synchronous convenience wrapper around :func:`recognize_wav_async`."""
    return asyncio.run(
        recognize_wav_async(
            wav_path,
            cancel_event=cancel_event,
            timeout_sec=timeout_sec,
        )
    )


def fetch_cover_art_url(title: str, artist: str, timeout_sec: float = 5.0) -> str:
    """Fetch a high-res 600x600 cover art URL via Apple's free iTunes Search API."""
    query = f"{artist} {title}".strip()
    if not query:
        return ""
    try:
        with httpx.Client(
            timeout=timeout_sec,
            headers={"User-Agent": APP_USER_AGENT},
            follow_redirects=True,
        ) as client:
            resp = client.get(
                ITUNES_SEARCH_URL,
                params={"term": query, "media": "music", "entity": "song", "limit": 3},
            )
            if resp.status_code != 200:
                return ""
            payload = resp.json()
        results = payload.get("results") or []
        for item in results:
            if not isinstance(item, dict):
                continue
            art = str(item.get("artworkUrl100") or item.get("artworkUrl60") or "").strip()
            if art:
                return art.replace("100x100bb", "600x600bb").replace("60x60bb", "600x600bb")
    except Exception as exc:
        logger.debug("iTunes cover art lookup failed: %s", exc)
    return ""


def recognize_with_fallback(
    wav_path: str,
    config: Optional[RecognitionConfig] = None,
    cancel_event: Optional[threading.Event] = None,
    on_stage: Optional[Callable[[str], None]] = None,
    on_download_progress: Optional[Callable[[float, float, float], None]] = None,
    timeout_sec: float = 9.0,
    prefer_side_channel_if_voice: bool = False,
    allow_extra_shazam_retry: bool = True,
    precomputed_side_wav: Optional[str] = None,
) -> tuple[Optional[TrackInfo], Optional[LyricsResult]]:
    """Run Shazam first (respecting 429 cooldown), then fall back to free local Vocal-to-Lyrics AI.

    Returns ``(TrackInfo, Optional[LyricsResult])``. When the Vocal AI fallback matches and
    verifies against LRCLIB, the pre-fetched ``LyricsResult`` is returned alongside the
    track so callers don't need a duplicate HTTP request.
    """
    cfg = config or RecognitionConfig()
    if cancel_event is not None and cancel_event.is_set():
        return (None, None)

    shazam_rate_err: Optional[ShazamRateLimitError] = None
    rem = shazam_cooldown_remaining()
    if rem > 0.0:
        shazam_rate_err = ShazamRateLimitError(
            f"Shazam cooling down ({int(round(rem))}s left)"
        )
        if not cfg.can_use_vocal_fallback:
            raise shazam_rate_err
        logger.info("Shazam in 429 cooldown (%.1fs left); skipping straight to Vocal AI", rem)
    else:
        # When Stage 1 (4s) already checked normal stereo and strong mono speech is present
        # over stereo music, spend our single Stage-2 Shazam call on the voice-cancelled L-R mix.
        used_side_as_primary = False
        if prefer_side_channel_if_voice:
            owns_side = precomputed_side_wav is None
            side_wav = (
                precomputed_side_wav
                if precomputed_side_wav is not None
                else create_side_channel_wav(wav_path, require_mono_dominance=True)
            )
            if side_wav is not None:
                used_side_as_primary = True
                try:
                    if on_stage is not None:
                        on_stage("Filtering mono voices (Shazam)...")
                    side_track = recognize_wav(
                        side_wav,
                        cancel_event=cancel_event,
                        timeout_sec=min(6.0, timeout_sec),
                    )
                    if side_track is not None:
                        side_track.provider = "Shazam (L-R)"
                        logger.info(
                            "Shazam matched after mono-voice cancellation (L-R): %s (offset=%.2fs)",
                            side_track.display_name,
                            side_track.match_offset,
                        )
                        return (side_track, None)
                except ShazamRateLimitError as exc:
                    shazam_rate_err = exc
                    if not cfg.can_use_vocal_fallback:
                        raise
                    logger.info("Shazam rate-limited on L-R retry; falling back to Vocal AI")
                finally:
                    if owns_side:
                        cleanup_wav_file(side_wav)

        if not used_side_as_primary and shazam_rate_err is None:
            if on_stage is not None:
                on_stage("Identifying track...")
            try:
                track = recognize_wav(
                    wav_path,
                    cancel_event=cancel_event,
                    timeout_sec=timeout_sec,
                )
                if track is not None:
                    return (track, None)
            except ShazamRateLimitError as exc:
                shazam_rate_err = exc
                if not cfg.can_use_vocal_fallback:
                    raise
                logger.info("Shazam rate-limited; falling back to free local Vocal AI")

        if cancel_event is not None and cancel_event.is_set():
            return (None, None)

        # Single-stage mode (no 4s early check): allow one L-R mono-voice cancellation retry
        # before spinning up local Whisper Vocal AI (strictly capped at <= 2 Shazam calls per spot).
        if (
            allow_extra_shazam_retry
            and not used_side_as_primary
            and shazam_rate_err is None
            and not is_shazam_rate_limited()
        ):
            owns_side = precomputed_side_wav is None
            side_wav = (
                precomputed_side_wav
                if precomputed_side_wav is not None
                else create_side_channel_wav(wav_path)
            )
            if side_wav is not None:
                try:
                    if on_stage is not None:
                        on_stage("Filtering mono voices (Shazam)...")
                    side_track = recognize_wav(
                        side_wav,
                        cancel_event=cancel_event,
                        timeout_sec=min(6.0, timeout_sec),
                    )
                    if side_track is not None:
                        side_track.provider = "Shazam (L-R)"
                        logger.info(
                            "Shazam matched after mono-voice cancellation (L-R): %s (offset=%.2fs)",
                            side_track.display_name,
                            side_track.match_offset,
                        )
                        return (side_track, None)
                except ShazamRateLimitError as exc:
                    shazam_rate_err = exc
                    if not cfg.can_use_vocal_fallback:
                        raise
                    logger.info("Shazam rate-limited on L-R retry; falling back to Vocal AI")
                finally:
                    if owns_side:
                        cleanup_wav_file(side_wav)

    if cancel_event is not None and cancel_event.is_set():
        return (None, None)

    if cfg.can_use_vocal_fallback:
        track, pre_lyrics = identify_by_vocals(
            wav_path,
            model_size=cfg.vocal_model_size,
            cancel_event=cancel_event,
            on_stage=on_stage,
            on_download_progress=on_download_progress,
        )
        if track is not None:
            return (track, pre_lyrics)

    if shazam_rate_err is not None:
        raise shazam_rate_err
    return (None, None)
