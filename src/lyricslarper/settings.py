"""Unified persistent application settings and multi-monitor geometry clamping."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from . import DEFAULT_CAPTURE_SECONDS, DEFAULT_CLICKTHROUGH_HOTKEY, DEFAULT_HOTKEY
from .history import get_app_data_dir

logger = logging.getLogger(__name__)


def clamp_rect_to_screens(
    x: int,
    y: int,
    width: int,
    height: int,
    screens: Sequence[tuple[int, int, int, int]],
) -> tuple[int, int, int, int]:
    """Clamp a saved window rect (x, y, w, h) onto available screen work areas.

    ``screens`` is a sequence of ``(left, top, width, height)`` screen work rects.
    Ensures an unplugged secondary monitor never strands the window off-screen.
    """
    w = max(200, int(width))
    h = max(90, int(height))
    if not screens:
        return (int(x), int(y), w, h)

    # Pick the screen with the largest intersection area, else nearest center
    best_screen = screens[0]
    best_area = -1
    for sx, sy, sw, sh in screens:
        ix1 = max(x, sx)
        iy1 = max(y, sy)
        ix2 = min(x + w, sx + sw)
        iy2 = min(y + h, sy + sh)
        area = max(0, ix2 - ix1) * max(0, iy2 - iy1)
        if area > best_area:
            best_area = area
            best_screen = (sx, sy, sw, sh)

    if best_area == 0:
        cx, cy = x + w / 2.0, y + h / 2.0
        best_screen = min(
            screens,
            key=lambda s: ((s[0] + s[2] / 2.0) - cx) ** 2 + ((s[1] + s[3] / 2.0) - cy) ** 2,
        )

    sx, sy, sw, sh = best_screen
    clamped_w = min(w, sw)
    clamped_h = min(h, sh)
    clamped_x = max(sx, min(int(x), sx + sw - clamped_w))
    clamped_y = max(sy, min(int(y), sy + sh - clamped_h))
    return (clamped_x, clamped_y, clamped_w, clamped_h)


@dataclass
class AppSettings:
    """User preferences & window placement persisted across sessions."""

    identify_hotkey: str = DEFAULT_HOTKEY
    clickthrough_hotkey: str = DEFAULT_CLICKTHROUGH_HOTKEY
    capture_duration: float = DEFAULT_CAPTURE_SECONDS
    audio_source: str = "system"  # "system" or "process" (also accepts legacy "discord")
    target_process: str = "Discord.exe"
    always_on_top: bool = False
    auto_spot: bool = False
    auto_media_sync: bool = True
    vocal_fallback_enabled: bool = True
    vocal_model_size: str = "small"  # "tiny", "base", "small"
    normal_geometry: Optional[list[int]] = None  # [x, y, w, h]
    overlay_position: Optional[list[int]] = None  # [x, y]

    def normalized(self) -> "AppSettings":
        src = (self.audio_source or "system").strip().lower()
        if src == "discord":
            src = "process"
        if src not in ("system", "process"):
            src = "system"

        target_proc = (self.target_process or "Discord.exe").strip() or "Discord.exe"
        id_hk = (self.identify_hotkey or DEFAULT_HOTKEY).strip() or DEFAULT_HOTKEY
        ct_hk = (self.clickthrough_hotkey or "").strip()

        model_size = (self.vocal_model_size or "small").strip().lower()
        if model_size not in ("tiny", "base", "small"):
            model_size = "small"

        try:
            dur = round(max(4.0, min(12.0, float(self.capture_duration))), 1)
        except (TypeError, ValueError):
            dur = DEFAULT_CAPTURE_SECONDS

        norm_geom = None
        if isinstance(self.normal_geometry, (list, tuple)) and len(self.normal_geometry) == 4:
            try:
                norm_geom = [int(v) for v in self.normal_geometry]
            except (TypeError, ValueError):
                norm_geom = None

        ov_pos = None
        if isinstance(self.overlay_position, (list, tuple)) and len(self.overlay_position) == 2:
            try:
                ov_pos = [int(v) for v in self.overlay_position]
            except (TypeError, ValueError):
                ov_pos = None

        return AppSettings(
            identify_hotkey=id_hk,
            clickthrough_hotkey=ct_hk,
            capture_duration=dur,
            audio_source=src,
            target_process=target_proc,
            always_on_top=bool(self.always_on_top),
            auto_spot=bool(self.auto_spot),
            auto_media_sync=bool(self.auto_media_sync),
            vocal_fallback_enabled=bool(self.vocal_fallback_enabled),
            vocal_model_size=model_size,
            normal_geometry=norm_geom,
            overlay_position=ov_pos,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self.normalized())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppSettings":
        if not isinstance(data, dict):
            return cls()
        return cls(
            identify_hotkey=str(data.get("identify_hotkey", DEFAULT_HOTKEY)),
            clickthrough_hotkey=str(data.get("clickthrough_hotkey", DEFAULT_CLICKTHROUGH_HOTKEY)),
            capture_duration=data.get("capture_duration", DEFAULT_CAPTURE_SECONDS),
            audio_source=str(data.get("audio_source", "system")),
            target_process=str(data.get("target_process", "Discord.exe")),
            always_on_top=bool(data.get("always_on_top", False)),
            auto_spot=bool(data.get("auto_spot", False)),
            auto_media_sync=bool(data.get("auto_media_sync", True)),
            vocal_fallback_enabled=bool(data.get("vocal_fallback_enabled", True)),
            vocal_model_size=str(data.get("vocal_model_size", "small")),
            normal_geometry=data.get("normal_geometry"),
            overlay_position=data.get("overlay_position"),
        ).normalized()


class SettingsStore:
    """JSON-backed persistence for AppSettings."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else (get_app_data_dir() / "settings.json")

    def load(self) -> AppSettings:
        if not self.path.exists():
            return AppSettings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return AppSettings.from_dict(raw)
        except Exception as exc:
            logger.warning("Failed to load settings from %s: %s", self.path, exc)
            return AppSettings()

    def save(self, settings: AppSettings) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(settings.normalized().to_dict(), indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.path)
        except Exception as exc:
            logger.warning("Failed to save settings to %s: %s", self.path, exc)
