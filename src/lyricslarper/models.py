"""Core data models and real-time lyric synchronization math."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Sequence


class AudioSourceMode(str, Enum):
    """Selectable audio capture source."""

    SYSTEM = "system"
    PROCESS = "process"
    DISCORD = "discord"  # Backward-compatible alias for per-process capture


@dataclass(frozen=True)
class LyricWord:
    """A single word/segment timestamp inside an Enhanced LRC line (<mm:ss.xx>word)."""

    time_sec: float
    text: str


@dataclass(frozen=True)
class LyricLine:
    """A single timestamped line from an LRC file (with optional word-level timing)."""

    time_sec: float
    text: str
    words: tuple[LyricWord, ...] = ()


@dataclass
class LyricsResult:
    """Normalized lyrics payload returned by LRCLIB or syncedlyrics."""

    synced_lines: list[LyricLine] = field(default_factory=list)
    plain_lyrics: str = ""
    source: str = ""
    instrumental: bool = False
    duration_sec: Optional[float] = None
    romanized_lines: Optional[list[str]] = None
    translated_lines: Optional[list[str]] = None
    translated_lang: str = ""

    @property
    def is_synced(self) -> bool:
        return bool(self.synced_lines)

    @property
    def has_lyrics(self) -> bool:
        return self.is_synced or bool(self.plain_lyrics.strip())


@dataclass
class TrackInfo:
    """Recognized song metadata and synchronization anchor."""

    title: str
    artist: str
    album: str = ""
    cover_art_url: str = ""
    share_url: str = ""
    match_offset: float = 0.0
    duration_sec: Optional[float] = None
    provider: str = ""
    embedded_lyrics: str = ""

    @property
    def display_name(self) -> str:
        if self.artist and self.title:
            return f"{self.artist} - {self.title}"
        return self.title or self.artist or "Unknown Track"


@dataclass
class CaptureResult:
    """Result of an audio capture session."""

    wav_path: str
    capture_started_at: float
    duration_sec: float
    rms: float
    is_silent: bool
    source_used: AudioSourceMode = AudioSourceMode.SYSTEM
    status_note: str = ""


def compute_playback_time(
    match_offset: float,
    capture_started_at: float,
    now: float,
    user_nudge_sec: float = 0.0,
) -> float:
    """Compute the live track playback position in seconds.

    Formula:
        current_time = match_offset + (now - capture_started_at) + user_nudge_sec
    """
    return float(match_offset) + (float(now) - float(capture_started_at)) + float(user_nudge_sec)


def find_active_line_index(lines: Sequence[LyricLine], current_time: float) -> int:
    """Return the index of the currently active lyric line, or -1 if before the first line.

    Assumes ``lines`` are sorted in ascending order of ``time_sec``.
    When multiple lines share an identical timestamp, returns the last such line.
    """
    if not lines:
        return -1
    timestamps = [line.time_sec for line in lines]
    idx = bisect_right(timestamps, current_time) - 1
    return idx if idx >= 0 else -1


def compute_nudge_for_target_time(
    target_time: float,
    match_offset: float,
    capture_started_at: float,
    now: float,
) -> float:
    """Compute the user_nudge_sec needed so playback position aligns with ``target_time``."""
    base_time = float(match_offset) + (float(now) - float(capture_started_at))
    return float(target_time) - base_time


def format_timestamp(seconds: float) -> str:
    """Format seconds as M:SS, clamping negative values to 0:00."""
    clamped = max(0, int(seconds))
    minutes, secs = divmod(clamped, 60)
    return f"{minutes}:{secs:02d}"
