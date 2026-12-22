"""Persistent per-song manual sync nudge store."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

from .history import get_app_data_dir
from .lyrics import clean_artist_name, clean_track_title
from .models import TrackInfo

logger = logging.getLogger(__name__)


class NudgeStore:
    """Remembers manual ``-0.5s / +0.5s`` lyric timing nudges per song."""

    def __init__(
        self,
        path: Optional[Path] = None,
        max_entries: int = 300,
    ) -> None:
        self._path = path if path is not None else (get_app_data_dir() / "nudges.json")
        self._max_entries = max(20, int(max_entries))
        self._data: Optional[dict[str, dict[str, Any]]] = None

    @staticmethod
    def make_key(track: TrackInfo) -> str:
        title = clean_track_title(track.title).lower().strip()
        artist = clean_artist_name(track.artist).lower().strip()
        if not title:
            return ""
        return f"{artist}||{title}"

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
            logger.debug("Could not load saved nudges: %s", exc)
            self._data = {}
        return self._data

    def get(self, track: Optional[TrackInfo]) -> float:
        """Return the saved manual nudge (seconds) for ``track``, or ``0.0``."""
        if track is None:
            return 0.0
        key = self.make_key(track)
        if not key:
            return 0.0
        store = self._ensure_loaded()
        entry = store.get(key)
        if not entry:
            return 0.0
        try:
            val = float(entry.get("nudge", 0.0))
            return round(max(-30.0, min(30.0, val)), 2)
        except (TypeError, ValueError):
            return 0.0

    def set(self, track: Optional[TrackInfo], nudge_sec: float) -> None:
        """Persist a manual nudge for ``track`` (clears the entry if reset to ~0.0s)."""
        if track is None:
            return
        key = self.make_key(track)
        if not key:
            return
        store = self._ensure_loaded()
        rounded = round(max(-30.0, min(30.0, float(nudge_sec))), 2)
        if abs(rounded) < 0.05:
            if key in store:
                store.pop(key, None)
                self._persist(store)
            return
        store[key] = {"nudge": rounded, "ts": time.time()}
        if len(store) > self._max_entries:
            ordered = sorted(store.items(), key=lambda kv: float(kv[1].get("ts") or 0.0))
            for old_k, _ in ordered[: len(store) - self._max_entries]:
                store.pop(old_k, None)
        self._persist(store)

    def _persist(self, store: dict[str, dict[str, Any]]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.debug("Could not save nudges: %s", exc)
