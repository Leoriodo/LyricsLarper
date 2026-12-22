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
from dataclasses import dataclass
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
_YOUTUBE_TOPIC_RE = re.compile(r"\s*-\s*topic\s*$", re.IGNORECASE)
_GENERIC_SMTC_ARTISTS = frozenset(
    {
        "",
        "youtube",
        "youtube music",
        "chrome",
        "google chrome",
        "helium",
        "microsoft edge",
        "edge",
        "firefox",
        "brave",
        "opera",
        "opera gx",
        "vimeo",
        "twitch",
        "soundcloud",
    }
)
SESSION_STALE_GRACE_SEC = 15.0
SMTC_CALL_TIMEOUT_SEC = 1.5


@dataclass(slots=True)
class SmtcSessionInfo:
    """Thread-safe snapshot of an active Windows SMTC media session."""

    app_id: str
    title: str
    artist: str
    album: str = ""
    is_playing: Optional[bool] = None
    live_pos_sec: Optional[float] = None
    end_sec: float = 0.0
    pos_mono_ts: float = 0.0

    def estimated_pos_now(self, now_mono: Optional[float] = None) -> Optional[float]:
        """Return the live playback position adjusted for elapsed wall time since last poll."""
        if self.live_pos_sec is None:
            return None
        pos = max(0.0, float(self.live_pos_sec))
        if self.is_playing is True and self.pos_mono_ts > 0.0:
            now = now_mono if now_mono is not None else time.monotonic()
            pos += max(0.0, now - self.pos_mono_ts)
        if self.end_sec > 0.0:
            pos = min(pos, float(self.end_sec))
        return pos


def parse_smtc_metadata(raw_title: str, raw_artist: str) -> tuple[str, str]:
    """Extract clean ``(title, artist)`` from raw Windows SMTC metadata (Spotify, YouTube, etc.)."""
    title = _LEADING_BADGE_RE.sub("", (raw_title or "").strip()).strip()
    artist = _YOUTUBE_TOPIC_RE.sub("", (raw_artist or "").strip()).strip()

    # YouTube browser tabs often put "Artist - Song Title (Official Video)" in title with generic artist
    if artist.lower() in _GENERIC_SMTC_ARTISTS and " - " in title:
        left, right = title.split(" - ", 1)
        left, right = left.strip(), right.strip()
        if left and right:
            artist = left
            title = right

    title = clean_track_title(title) or title
    return title, artist


def read_smtc_thumbnail_bytes(app_id: str, timeout_sec: float = 1.5) -> bytes:
    """Read PNG/JPEG cover art bytes directly from a Windows SMTC session's thumbnail stream."""
    if not app_id or not is_smtc_available():
        return b""

    async def _fetch() -> bytes:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as SessionManager,
        )
        from winrt.windows.storage.streams import DataReader

        manager = await asyncio.wait_for(SessionManager.request_async(), timeout=timeout_sec)
        sessions = list(manager.get_sessions() or [])
        base_app_id = app_id.split("#", 1)[0]
        target = None
        for s in sessions:
            sid = str(getattr(s, "source_app_user_model_id", "") or "")
            if sid == app_id or sid == base_app_id:
                target = s
                break
        if target is None:
            return b""
        props = await asyncio.wait_for(
            target.try_get_media_properties_async(), timeout=timeout_sec
        )
        if props is None or props.thumbnail is None:
            return b""
        stream = await asyncio.wait_for(props.thumbnail.open_read_async(), timeout=timeout_sec)
        size = int(getattr(stream, "size", 0) or 0)
        if size <= 0 or size > 4 * 1024 * 1024:
            return b""
        reader = DataReader(stream)
        await asyncio.wait_for(reader.load_async(size), timeout=timeout_sec)
        buf = bytearray(size)
        reader.read_bytes(buf)
        return bytes(buf)

    try:
        return asyncio.run(_fetch())
    except Exception as exc:
        logger.debug("SMTC thumbnail read skipped for %s: %s", app_id, exc)
        return b""


def _norm_media_text(text: str) -> str:
    """Normalize a media title/artist for fuzzy cross-player comparison."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", ascii_ish.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _compact_alnum(text: str) -> str:
    """Remove all spaces from normalized text so 'M.A.I' matches 'MAI' and 'Solifican 12' matches 'Solifican12'."""
    return re.sub(r"\s+", "", _norm_media_text(text))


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
    if not ta or not tb:
        return False
    if ta != tb and _compact_alnum(ta) != _compact_alnum(tb):
        return False

    aa = _norm_media_text(artist_a or "")
    ab = _norm_media_text(artist_b or "")
    if not aa or not ab:
        return True
    return aa == ab or _compact_alnum(aa) == _compact_alnum(ab)


def smtc_artist_matches_track(smtc_title: str, smtc_artist: str, track: Optional[TrackInfo]) -> bool:
    """Return True if a Windows SMTC session's title/artist mentions the active track's artist."""
    if track is None:
        return False
    norm_smtc_title = _norm_media_text(_LEADING_BADGE_RE.sub("", smtc_title or ""))
    norm_smtc_artist = _norm_media_text(smtc_artist)
    smtc_combined = f"{norm_smtc_title} {norm_smtc_artist}".strip()
    if not smtc_combined:
        return False
    norm_track_artist = _norm_media_text(clean_artist_name(track.artist))
    artist_tokens = [w for w in norm_track_artist.split() if len(w) >= 3]
    if not artist_tokens:
        return False
    return any(tok in smtc_combined for tok in artist_tokens)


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

    compact_track = _compact_alnum(norm_track_title)
    compact_smtc = _compact_alnum(norm_smtc_title)

    # Check whether the track title matches the SMTC title (e.g. Spotify exact title,
    # YouTube "Artist - Track Title (Official Music Video)", or punctuation variants like M.A.I / MAI).
    title_in_smtc = (
        norm_track_title == norm_smtc_title
        or norm_track_title in norm_smtc_title
        or (len(norm_smtc_title) >= 4 and norm_smtc_title in norm_track_title)
        or (len(compact_track) >= 3 and compact_track == compact_smtc)
        or (len(compact_track) >= 4 and compact_track in compact_smtc)
        or (len(compact_smtc) >= 4 and compact_smtc in compact_track)
    )
    if not title_in_smtc:
        return False

    # If the title is short (e.g. "Home", "Base", "Love"), also require artist overlap
    # so an unrelated video containing that word in its title cannot hijack playback.
    if len(compact_track) < 6 and norm_track_artist:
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

    # Always catch explicit restart-to-zero seeks (e.g. clicking 0:00 from 0:01.6)
    if curr_pos <= 0.6 and prev_pos >= 1.4:
        return round(curr_pos - prev_pos, 2)

    if abs(delta) >= float(threshold_sec):
        return round(delta, 2)
    return None


class WindowsMediaObserver(QObject):
    """Lightweight background poller for Windows SMTC playback state, seeks & track changes.

    Monitors all active Windows SMTC sessions independently and includes each session's
    ``(title, artist)`` so LyricsLarper only pauses/resumes/seeks when the *matching* song's
    player changes state (ignoring unrelated browser videos or other apps).

    Emits:
      - ``playback_playing_changed(bool, str, str, str)`` -> ``(is_playing, smtc_title, smtc_artist, app_id)``
      - ``media_track_changed(str, str, str, str, bool, str)`` -> ``(new_title, new_artist, prev_title, prev_artist, is_playing, app_id)``
      - ``media_seeked(float, float, str, str, str)`` -> ``(delta_sec, new_pos_sec, smtc_title, smtc_artist, app_id)``
    """

    playback_playing_changed = Signal(bool, str, str, str)
    media_track_changed = Signal(str, str, str, str, bool, str)
    media_seeked = Signal(float, float, str, str, str)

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
        self._snapshot_lock = threading.Lock()
        # app_id -> SmtcSessionInfo
        self._sessions_snapshot: dict[str, SmtcSessionInfo] = {}

    def get_sessions_snapshot(self) -> list[SmtcSessionInfo]:
        """Return a thread-safe snapshot of active SMTC sessions."""
        with self._snapshot_lock:
            return list(self._sessions_snapshot.values())

    def get_session_by_id(self, app_id: str) -> Optional[SmtcSessionInfo]:
        """Return the latest snapshot for ``app_id``, or ``None`` if absent."""
        if not app_id:
            return None
        with self._snapshot_lock:
            return self._sessions_snapshot.get(app_id)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def start(self) -> bool:
        if not is_smtc_available():
            logger.info("SMTC unavailable on this environment (winrt-Windows.Media.Control missing)")
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="SMTC-Observer", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        wake_cb = getattr(self, "_wake_loop_cb", None)
        if callable(wake_cb):
            try:
                wake_cb()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def _run_loop(self) -> None:
        try:
            asyncio.run(self._async_poll())
        except Exception as exc:
            logger.warning("SMTC observer loop exited: %s", exc)

    async def _async_poll(self) -> None:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as SessionManager,
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
        )

        loop = asyncio.get_running_loop()
        wake_event = asyncio.Event()

        def _signal_wake(*_args) -> None:
            try:
                loop.call_soon_threadsafe(wake_event.set)
            except Exception:
                pass

        self._wake_loop_cb = _signal_wake

        manager = None
        mgr_tokens: list[tuple[str, object]] = []
        # app_id -> (session_obj, [(event_name, token), ...])
        session_event_hooks: dict[str, tuple[object, list[tuple[str, object]]]] = {}

        def _detach_session_hooks(app_id: str) -> None:
            hook = session_event_hooks.pop(app_id, None)
            if not hook:
                return
            sess_obj, tokens = hook
            for ev_name, tok in tokens:
                try:
                    getattr(sess_obj, f"remove_{ev_name}")(tok)
                except Exception:
                    pass

        def _detach_all_hooks() -> None:
            for aid in list(session_event_hooks.keys()):
                _detach_session_hooks(aid)
            nonlocal manager
            if manager is not None:
                for ev_name, tok in mgr_tokens:
                    try:
                        getattr(manager, f"remove_{ev_name}")(tok)
                    except Exception:
                        pass
            mgr_tokens.clear()

        def _attach_session_hooks(app_id: str, session_obj: object) -> None:
            if app_id in session_event_hooks:
                return
            tokens: list[tuple[str, object]] = []
            for ev_name in ("media_properties_changed", "playback_info_changed"):
                adder = getattr(session_obj, f"add_{ev_name}", None)
                if callable(adder):
                    try:
                        tokens.append((ev_name, adder(_signal_wake)))
                    except Exception:
                        pass
            if tokens:
                session_event_hooks[app_id] = (session_obj, tokens)

        # Track per-session (app_id) playback, metadata & timeline independently so unrelated
        # tabs/apps never overwrite each other's state.
        session_playing: dict[str, bool] = {}
        session_track: dict[str, tuple[str, str]] = {}
        # app_id -> (live_pos_sec, monotonic_ts, was_playing)
        session_timeline: dict[str, tuple[float, float, bool]] = {}
        session_last_seen: dict[str, float] = {}
        logged_apps: set[str] = set()
        consecutive_prop_timeouts: dict[str, int] = {}

        try:
            while not self._stop_event.is_set():
                any_playing = False
                try:
                    if manager is None:
                        try:
                            manager = await asyncio.wait_for(
                                SessionManager.request_async(), timeout=3.0
                            )
                            for ev_name in ("sessions_changed", "current_session_changed"):
                                adder = getattr(manager, f"add_{ev_name}", None)
                                if callable(adder):
                                    try:
                                        mgr_tokens.append((ev_name, adder(_signal_wake)))
                                    except Exception:
                                        pass
                            logger.info("SMTC observer started (event-driven)")
                        except Exception as exc:
                            logger.warning("SMTC SessionManager unavailable (retrying): %s", exc)
                            self._stop_event.wait(2.0)
                            continue

                    if self._enabled:
                        sessions = []
                        try:
                            all_sessions = manager.get_sessions()
                            if all_sessions:
                                sessions = list(all_sessions)
                        except Exception as exc:
                            logger.warning("SMTC get_sessions failed (re-acquiring manager): %s", exc)
                            _detach_all_hooks()
                            manager = None
                            self._stop_event.wait(1.0)
                            continue
                        if not sessions:
                            try:
                                cur = manager.get_current_session()
                                if cur is not None:
                                    sessions = [cur]
                            except Exception:
                                pass

                        active_ids: set[str] = set()
                        seen_app_counts: dict[str, int] = {}
                        live_snapshot: dict[str, SmtcSessionInfo] = {}
                        now_mono = time.monotonic()
                        now_utc = datetime.now(timezone.utc)

                        for idx, session in enumerate(sessions):
                            try:
                                raw_app_id = str(
                                    getattr(session, "source_app_user_model_id", "") or f"session-{idx}"
                                )
                                count = seen_app_counts.get(raw_app_id, 0)
                                seen_app_counts[raw_app_id] = count + 1
                                app_id = raw_app_id if count == 0 else f"{raw_app_id}#{count}"
                                active_ids.add(app_id)
                                session_last_seen[app_id] = now_mono
                                _attach_session_hooks(app_id, session)

                                title = ""
                                artist = ""
                                album = ""
                                props_ok = False
                                try:
                                    props = await asyncio.wait_for(
                                        session.try_get_media_properties_async(),
                                        timeout=SMTC_CALL_TIMEOUT_SEC,
                                    )
                                    if props is not None:
                                        title = (props.title or "").strip()
                                        artist = (props.artist or "").strip()
                                        album = (getattr(props, "album_title", "") or "").strip()
                                        props_ok = True
                                    consecutive_prop_timeouts.pop(app_id, None)
                                except asyncio.TimeoutError:
                                    n_to = consecutive_prop_timeouts.get(app_id, 0) + 1
                                    consecutive_prop_timeouts[app_id] = n_to
                                    if n_to in (1, 10):
                                        logger.warning(
                                            "SMTC media properties timed out for %s (count=%d)",
                                            app_id,
                                            n_to,
                                        )
                                except Exception as exc:
                                    logger.debug("SMTC media properties error for %s: %s", app_id, exc)

                                info = session.get_playback_info()
                                status = info.playback_status if info is not None else None
                                if status == PlaybackStatus.PLAYING:
                                    is_playing: Optional[bool] = True
                                    any_playing = True
                                elif status in (PlaybackStatus.PAUSED, PlaybackStatus.STOPPED):
                                    is_playing = False
                                else:
                                    is_playing = None

                                prev_key = session_track.get(app_id)
                                eff_title = title or (prev_key[0] if prev_key and not props_ok else "")
                                eff_artist = artist or (prev_key[1] if prev_key and not props_ok else "")

                                # Read timeline up front so snapshots always carry accurate pos/end
                                live_pos: Optional[float] = None
                                end_sec = 0.0
                                if is_playing is not None and eff_title:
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
                                    except Exception:
                                        pass

                                if eff_title:
                                    live_snapshot[app_id] = SmtcSessionInfo(
                                        app_id=app_id,
                                        title=eff_title,
                                        artist=eff_artist,
                                        album=album,
                                        is_playing=is_playing,
                                        live_pos_sec=live_pos,
                                        end_sec=end_sec,
                                        pos_mono_ts=now_mono if live_pos is not None else 0.0,
                                    )
                                    if app_id not in logged_apps:
                                        logged_apps.add(app_id)
                                        logger.info(
                                            "SMTC detected session [%s]: '%s' — '%s' (playing=%s)",
                                            app_id,
                                            eff_title,
                                            eff_artist,
                                            is_playing,
                                        )

                                # 1. Detect track changes BEFORE play/pause changes so track skips
                                #    don't emit a misleading pause on the new track title first.
                                track_changed = False
                                if title:
                                    key = (title, artist)
                                    if prev_key is not None and not is_same_smtc_track(
                                        title, artist, prev_key[0], prev_key[1]
                                    ):
                                        track_changed = True
                                        session_timeline.pop(app_id, None)
                                        logger.info(
                                            "SMTC track change [%s]: '%s' (%s) -> '%s' (%s) [playing=%s]",
                                            app_id,
                                            prev_key[0],
                                            prev_key[1],
                                            title,
                                            artist,
                                            is_playing is not False,
                                        )
                                        self.media_track_changed.emit(
                                            title,
                                            artist,
                                            prev_key[0],
                                            prev_key[1],
                                            is_playing is not False,
                                            app_id,
                                        )
                                        session_track[app_id] = key
                                    elif prev_key is None or artist or not prev_key[1]:
                                        session_track[app_id] = key

                                # 2. Detect play / pause transitions (only when we have a known title)
                                prev_playing = session_playing.get(app_id)
                                if is_playing is not None and eff_title:
                                    if not track_changed and prev_playing is not None and is_playing != prev_playing:
                                        logger.info(
                                            "SMTC playback [%s]: %s — '%s' (%s)",
                                            app_id,
                                            "PLAYING" if is_playing else "PAUSED",
                                            eff_title,
                                            eff_artist,
                                        )
                                        self.playback_playing_changed.emit(
                                            is_playing, eff_title, eff_artist, app_id
                                        )
                                    session_playing[app_id] = is_playing

                                # 3. Detect forward/rewind seeks from timeline position
                                if not track_changed and is_playing is not None and live_pos is not None and eff_title:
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
                                            self.media_seeked.emit(
                                                delta, live_pos, eff_title, eff_artist, app_id
                                            )
                                    session_timeline[app_id] = (live_pos, now_mono, is_playing)
                            except Exception as exc:
                                logger.debug("SMTC session poll error: %s", exc)
                                continue

                        with self._snapshot_lock:
                            self._sessions_snapshot = live_snapshot

                        # Detach event hooks for sessions that vanished immediately,
                        # but keep session_track for grace period so Chromium track switches never drop prev_key!
                        for stale_id in list(session_event_hooks.keys()):
                            if stale_id not in active_ids:
                                _detach_session_hooks(stale_id)

                        for stale_id in list(session_last_seen.keys()):
                            if stale_id not in active_ids:
                                session_timeline.pop(stale_id, None)
                                if now_mono - session_last_seen[stale_id] >= SESSION_STALE_GRACE_SEC:
                                    session_last_seen.pop(stale_id, None)
                                    session_playing.pop(stale_id, None)
                                    session_track.pop(stale_id, None)
                                    consecutive_prop_timeouts.pop(stale_id, None)
                except Exception as exc:
                    logger.warning("SMTC poll tick error: %s", exc)

                if self._stop_event.is_set():
                    break

                # Event-driven wait: wakes in <20ms on play/pause/track-change events,
                # while falling back to a 0.75s timeline poll while playing (1.5s when idle).
                wait_sec = max(self._poll_interval, 0.75) if any_playing else 1.5
                wake_event.clear()
                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=wait_sec)
                    # Tiny 40ms coalesce so back-to-back title+playback events read in one tick
                    await asyncio.sleep(0.04)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._wake_loop_cb = None
            _detach_all_hooks()
