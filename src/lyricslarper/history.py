"""Persistent song identification history log."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import APP_NAME
from .models import TrackInfo

logger = logging.getLogger(__name__)


def get_app_data_dir() -> Path:
    """Return the per-user LyricsLarper config/data directory.

    Automatically migrates an existing legacy ``SongSpotter`` data folder on first run
    so saved settings, themes, history, and downloaded local Whisper models are preserved.
    """
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        new_dir = Path(local_app_data) / APP_NAME
        legacy_dir = Path(local_app_data) / "SongSpotter"
    else:
        new_dir = Path.home() / f".{APP_NAME.lower()}"
        legacy_dir = Path.home() / ".songspotter"

    if not new_dir.exists() and legacy_dir.exists() and legacy_dir != new_dir:
        try:
            legacy_dir.rename(new_dir)
        except OSError:
            # If a file in the legacy folder is currently open (e.g. log), fall back gracefully
            return legacy_dir
    return new_dir


@dataclass
class HistoryEntry:
    """A single recorded song identification entry."""

    title: str
    artist: str
    album: str = ""
    cover_art_url: str = ""
    share_url: str = ""
    identified_at: str = ""
    source: str = "system"

    @property
    def display_name(self) -> str:
        if self.artist and self.title:
            return f"{self.artist} - {self.title}"
        return self.title or self.artist or "Unknown Track"

    @property
    def formatted_time(self) -> str:
        if not self.identified_at:
            return ""
        try:
            dt = datetime.fromisoformat(self.identified_at)
            now = datetime.now()
            time_str = dt.strftime("%I:%M %p").lstrip("0")
            if dt.date() == now.date():
                return f"Today, {time_str}"
            if dt.year == now.year:
                return f"{dt.strftime('%b %d')}, {time_str}"
            return f"{dt.strftime('%b %d %Y')}, {time_str}"
        except ValueError:
            return self.identified_at

    def to_track_info(self) -> TrackInfo:
        return TrackInfo(
            title=self.title,
            artist=self.artist,
            album=self.album,
            cover_art_url=self.cover_art_url,
            share_url=self.share_url,
            match_offset=0.0,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Optional["HistoryEntry"]:
        if not isinstance(data, dict):
            return None
        title = str(data.get("title") or "").strip()
        artist = str(data.get("artist") or "").strip()
        if not title and not artist:
            return None
        return cls(
            title=title,
            artist=artist,
            album=str(data.get("album") or "").strip(),
            cover_art_url=str(data.get("cover_art_url") or "").strip(),
            share_url=str(data.get("share_url") or "").strip(),
            identified_at=str(data.get("identified_at") or "").strip(),
            source=str(data.get("source") or "system").strip() or "system",
        )


class HistoryStore:
    """JSON-backed store of identified songs, newest first."""

    def __init__(
        self,
        path: Optional[Path] = None,
        max_entries: int = 200,
    ) -> None:
        self.path = Path(path) if path is not None else (get_app_data_dir() / "history.json")
        self.max_entries = max(1, int(max_entries))

    def load(self) -> list[HistoryEntry]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return []
            entries: list[HistoryEntry] = []
            for item in raw:
                entry = HistoryEntry.from_dict(item)
                if entry is not None:
                    entries.append(entry)
            return entries[: self.max_entries]
        except Exception as exc:
            logger.warning("Failed to load song history from %s: %s", self.path, exc)
            return []

    def save(self, entries: list[HistoryEntry]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = [e.to_dict() for e in entries[: self.max_entries]]
            tmp_path = self.path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, self.path)
        except Exception as exc:
            logger.warning("Failed to save song history to %s: %s", self.path, exc)

    def add(
        self,
        track: TrackInfo,
        source: str = "system",
        dedupe_window_sec: float = 20.0,
        now: Optional[datetime] = None,
    ) -> HistoryEntry:
        """Record an identified track, deduplicating back-to-back repeats within ``dedupe_window_sec``."""
        timestamp = now or datetime.now()
        entry = HistoryEntry(
            title=track.title,
            artist=track.artist,
            album=track.album,
            cover_art_url=track.cover_art_url,
            share_url=track.share_url,
            identified_at=timestamp.isoformat(timespec="seconds"),
            source=source,
        )

        entries = self.load()
        if entries and dedupe_window_sec > 0:
            latest = entries[0]
            if (
                latest.title.lower() == entry.title.lower()
                and latest.artist.lower() == entry.artist.lower()
            ):
                try:
                    prev_dt = datetime.fromisoformat(latest.identified_at)
                    if abs((timestamp - prev_dt).total_seconds()) <= dedupe_window_sec:
                        entries[0] = entry
                        self.save(entries)
                        return entry
                except ValueError:
                    pass

        entries.insert(0, entry)
        entries = entries[: self.max_entries]
        self.save(entries)
        return entry

    def remove_at(self, index: int) -> list[HistoryEntry]:
        entries = self.load()
        if 0 <= index < len(entries):
            entries.pop(index)
            self.save(entries)
        return entries

    def clear(self) -> None:
        self.save([])

    @staticmethod
    def filter_entries(entries: list[HistoryEntry], query: str) -> list[HistoryEntry]:
        q = (query or "").strip().lower()
        if not q:
            return list(entries)
        return [
            e
            for e in entries
            if q in e.title.lower()
            or q in e.artist.lower()
            or q in e.album.lower()
            or q in e.source.lower()
        ]
