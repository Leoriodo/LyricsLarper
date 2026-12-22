"""Optional Windows SMTC (System Media Transport Controls) observer for play/pause, seek & track changes."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
import sys
import threading
import time
import unicodedata
from datetime import datetime, timezone
from typing import Optional

from PySide6.QtCore import QObject, Signal

from .lyrics import clean_artist_name, clean_track_title
from .models import TrackInfo

logger = logging.getLogger(__name__)


def is_smtc_available() -> bool:
    """Return True if winrt-Windows.Media.Control is installed on Windows (zero-cost spec check)."""
    if sys.platform != "win32":
        return False
    try:
        return importlib.util.find_spec("winrt.windows.media.control") is not None
    except Exception:
        return False


_LEADING_BADGE_RE = re.compile(r"^\s*[\(\[]\d+[\)\]]\s*")


def _norm_media_text(text: str) -> str:
    """Normalize a media title/artist for fuzzy cross-player comparison."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", ascii_ish.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def is_same_smtc_track(
    title_a: str,
    artist_a: str,
    title_b: str,
    artist_b: str,
) -> bool:
    """Return True when two SMTC ``(title, artist)`` pairs represent the same track.

    Ignores leading browser notification counters like ``(1) `` / ``[2] `` and
    handles players that populate artist metadata slightly after the title.
    """
    ta = _norm_media_text(_LEADING_BADGE_RE.sub("", title_a or ""))
    tb = _norm_media_text(_LEADING_BADGE_RE.sub("", title_b or ""))
    if not ta or not tb or ta != tb:
        return False

    aa = _norm_media_text(artist_a or "")
    ab = _norm_media_text(artist_b or "")
    if not aa or not ab:
        return True
    return aa == ab


def smtc_matches_track(smtc_title: str, smtc_artist: str, track: Optional[TrackInfo]) -> bool:
    """Return True only if a Windows SMTC media session matches LyricsLarper's active ``track``.

    Prevents pausing an unrelated YouTube video or background player from pausing lyrics
    for a song spotted from Discord or another app.
    """
    if track is None:
        return False

    norm_smtc_title = _norm_media_text(_LEADING_BADGE_RE.sub("", smtc_title or ""))
    norm_smtc_artist = _norm_media_text(smtc_artist)
    smtc_combined = f"{norm_smtc_title} {norm_smtc_artist}".strip()
    if not smtc_combined:
        return False

    norm_track_title = _norm_media_text(clean_track_title(track.title))
    norm_track_artist = _norm_media_text(clean_artist_name(track.artist))
    if not norm_track_title:
        return False

    # Check whether the track title matches the SMTC title (e.g. Spotify exact title
    # or YouTube "Artist - Track Title (Official Music Video)").
    title_in_smtc = (
        norm_track_title == norm_smtc_title
        or norm_track_title in norm_smtc_title
        or (len(norm_smtc_title) >= 5 and norm_smtc_title in norm_track_title)
    )
    if not title_in_smtc:
        return False

    # If the title is short (e.g. "Home", "Base", "Love"), also require artist overlap
    # so an unrelated video containing that word in its title cannot hijack playback.
    if len(norm_track_title) < 6 and norm_track_artist:
        artist_tokens = [w for w in norm_track_artist.split() if len(w) >= 3]
        if artist_tokens and not any(tok in smtc_combined for tok in artist_tokens):
            return False

    # If SMTC explicitly provides a non-generic artist and it completely disagrees with
    # both track artist and SMTC title, verify artist presence when title is a single word.
    if len(norm_track_title.split()) == 1 and norm_track_artist:
        artist_tokens = [w for w in norm_track_artist.split() if len(w) >= 3]
        if artist_tokens and not any(tok in smtc_combined for tok in artist_tokens):
            return False

    return True


def compute_smtc_live_position(
    position_sec: float,
    end_sec: float,
    last_updated_utc: Optional[datetime],
    is_playing: bool,
    now_utc: Optional[datetime] = None,
) -> Optional[float]:
    """Compute the live playback timestamp (seconds) from Windows SMTC timeline properties.

    Returns ``None`` if the player does not report a valid timeline (e.g. ``end_time == 0``
    and ``position == 0`` or a bogus epoch timestamp).
    """
    if end_sec <= 0.0 and position_sec <= 0.0:
        return None

    pos = max(0.0, float(position_sec))
    if is_playing:
        if last_updated_utc is None:
            return None
        try:
            if last_updated_utc.year < 2000:
                return None
            ref_utc = (
                last_updated_utc
                if last_updated_utc.tzinfo is not None
                else last_updated_utc.replace(tzinfo=timezone.utc)
            )
            now = now_utc if now_utc is not None else datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            elapsed = (now - ref_utc).total_seconds()
            if -2.0 <= elapsed <= 7200.0:
                pos += max(0.0, elapsed)
            else:
                return None
        except Exception:
            return None

    if end_sec > 0.0:
        pos = min(pos, float(end_sec))
    return pos


def detect_smtc_seek_delta(
    prev_pos: float,
    curr_pos: float,
    dt_sec: float,
    prev_playing: bool,
    curr_playing: bool,
    threshold_sec: float = 2.0,
) -> Optional[float]:
    """Return the signed seek jump (seconds) when a player scrubs/skips, else ``None``.

    Using a relative delta preserves video-intro offsets (e.g. a 15s YouTube intro) and
    any manual ``-0.5s / +0.5s`` lyric nudge while instantly tracking forward/backward seeks.
    """
    dt = max(0.0, float(dt_sec))
    if prev_playing and curr_playing:
        delta = curr_pos - (prev_pos + dt)
    elif not prev_playing and not curr_playing:
        delta = curr_pos - prev_pos
    else:
        # During a play/pause state flip, valid non-seek positions lie in [prev_pos, prev_pos + dt]
        d_paused = curr_pos - prev_pos
        d_playing = curr_pos - (prev_pos + dt)
        if (d_paused <= 0.0 <= d_playing) or (d_playing <= 0.0 <= d_paused):
            return None
        delta = d_paused if abs(d_paused) < abs(d_playing) else d_playing

    if abs(delta) >= float(threshold_sec):
        return round(delta, 2)
    return None


class WindowsMediaObserver(QObject):
    """Lightweight background poller for Windows SMTC playback state, seeks & track changes.

    Monitors all active Windows SMTC sessions independently and includes each session's
    ``(title, artist)`` so LyricsLarper only pauses/resumes/seeks when the *matching* song's
    player changes state (ignoring unrelated browser videos or other apps).

    Emits:
      - ``playback_playing_changed(bool, str, str)`` -> ``(is_playing, smtc_title, smtc_artist)``
      - ``media_track_changed(str, str, str, str, bool)`` -> ``(new_title, new_artist, prev_title, prev_artist, is_playing)``
      - ``media_seeked(float, float, str, str)`` -> ``(delta_sec, new_pos_sec, smtc_title, smtc_artist)``
    """

    playback_playing_changed = Signal(bool, str, str)
    media_track_changed = Signal(str, str, str, str, bool)
    media_seeked = Signal(float, float, str, str)

    def __init__(
        self,
        poll_interval_sec: float = 0.5,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._poll_interval = max(0.30, float(poll_interval_sec))
        self._enabled = True
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def start(self) -> bool:
        if not is_smtc_available():
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="SMTC-Observer", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.2)
        self._thread = None

    def _run_loop(self) -> None:
        try:
            asyncio.run(self._async_poll())
        except Exception as exc:
            logger.debug("SMTC observer stopped: %s", exc)

    async def _async_poll(self) -> None:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as SessionManager,
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
        )

        try:
            manager = await SessionManager.request_async()
        except Exception as exc:
            logger.debug("SMTC SessionManager unavailable: %s", exc)
            return

        # Track per-session (app_id) playback, metadata & timeline independently so unrelated
        # tabs/apps never overwrite each other's state.
        session_playing: dict[str, bool] = {}
        session_track: dict[str, tuple[str, str]] = {}
        # app_id -> (live_pos_sec, monotonic_ts, was_playing)
        session_timeline: dict[str, tuple[float, float, bool]] = {}

        while not self._stop_event.is_set():
            try:
                if self._enabled:
                    sessions = []
                    try:
                        all_sessions = manager.get_sessions()
                        if all_sessions:
                            sessions = list(all_sessions)
                    except Exception:
                        pass
                    if not sessions:
                        cur = manager.get_current_session()
                        if cur is not None:
                            sessions = [cur]

                    active_ids: set[str] = set()
                    now_mono = time.monotonic()
                    now_utc = datetime.now(timezone.utc)
                    for idx, session in enumerate(sessions):
                        try:
                            app_id = str(getattr(session, "source_app_user_model_id", "") or f"session-{idx}")
                            active_ids.add(app_id)

                            title = ""
                            artist = ""
                            try:
                                props = await session.try_get_media_properties_async()
                                if props is not None:
                                    title = (props.title or "").strip()
                                    artist = (props.artist or "").strip()
                            except Exception:
                                pass

                            info = session.get_playback_info()
                            status = info.playback_status if info is not None else None
                            if status == PlaybackStatus.PLAYING:
                                is_playing: Optional[bool] = True
                            elif status in (PlaybackStatus.PAUSED, PlaybackStatus.STOPPED):
                                is_playing = False
                            else:
                                is_playing = None

                            prev_playing = session_playing.get(app_id)
                            if is_playing is not None:
                                if prev_playing is not None and is_playing != prev_playing:
                                    self.playback_playing_changed.emit(is_playing, title, artist)
                                session_playing[app_id] = is_playing

                            track_changed = False
                            key = (title, artist)
                            if title:
                                prev_key = session_track.get(app_id)
                                if prev_key is not None and not is_same_smtc_track(
                                    title, artist, prev_key[0], prev_key[1]
                                ):
                                    track_changed = True
                                    session_timeline.pop(app_id, None)
                                    self.media_track_changed.emit(
                                        title,
                                        artist,
                                        prev_key[0],
                                        prev_key[1],
                                        is_playing is not False,
                                    )
                                    session_track[app_id] = key
                                elif prev_key is None or artist or not prev_key[1]:
                                    session_track[app_id] = key

                            # Poll timeline position to detect forward/rewind seeks
                            if not track_changed and is_playing is not None and title:
                                try:
                                    tl = session.get_timeline_properties()
                                    if tl is not None:
                                        pos_td = getattr(tl, "position", None)
                                        end_td = getattr(tl, "end_time", None)
                                        upd_dt = getattr(tl, "last_updated_time", None)
                                        pos_sec = pos_td.total_seconds() if pos_td is not None else 0.0
                                        end_sec = end_td.total_seconds() if end_td is not None else 0.0
                                        live_pos = compute_smtc_live_position(
                                            position_sec=pos_sec,
                                            end_sec=end_sec,
                                            last_updated_utc=upd_dt,
                                            is_playing=is_playing,
                                            now_utc=now_utc,
                                        )
                                        if live_pos is not None:
                                            prev_tl = session_timeline.get(app_id)
                                            if prev_tl is not None:
                                                prev_pos, prev_mono, prev_tl_playing = prev_tl
                                                delta = detect_smtc_seek_delta(
                                                    prev_pos=prev_pos,
                                                    curr_pos=live_pos,
                                                    dt_sec=now_mono - prev_mono,
                                                    prev_playing=prev_tl_playing,
                                                    curr_playing=is_playing,
                                                )
                                                if delta is not None:
                                                    self.media_seeked.emit(delta, live_pos, title, artist)
                                            session_timeline[app_id] = (live_pos, now_mono, is_playing)
                                except Exception:
                                    pass
                        except Exception:
                            continue

                    # Prune closed sessions so stale state doesn't accumulate
                    for stale_id in list(session_playing.keys()):
                        if stale_id not in active_ids:
                            session_playing.pop(stale_id, None)
                            session_track.pop(stale_id, None)
                            session_timeline.pop(stale_id, None)
            except Exception as exc:
                logger.debug("SMTC poll tick skipped: %s", exc)

            # Interruptible sleep
            self._stop_event.wait(self._poll_interval)
