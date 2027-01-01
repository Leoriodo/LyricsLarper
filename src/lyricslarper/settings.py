"""Unified persistent application settings and multi-monitor geometry clamping."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from . import DEFAULT_CAPTURE_SECONDS, DEFAULT_CLICKTHROUGH_HOTKEY, DEFAULT_HOTKEY
from .history import get_app_data_dir
from .translator import normalize_translation_target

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
class GameOverlayProfile:
    """Saved Compact Overlay placement & behavior rule for a specific app or game executable."""

    process_name: str
    display_name: str = ""
    overlay_x: int = 80
    overlay_y: int = 40
    click_through: bool = True
    enabled: bool = True
    auto_activate: bool = True

    @property
    def label(self) -> str:
        name = (self.display_name or "").strip()
        if name:
            return name
        proc = (self.process_name or "").strip()
        return proc[:-4] if proc.lower().endswith(".exe") else proc

    def normalized(self) -> "GameOverlayProfile":
        proc = (self.process_name or "").strip()
        disp = (self.display_name or "").strip()
        try:
            ox = int(self.overlay_x)
        except (TypeError, ValueError):
            ox = 80
        try:
            oy = int(self.overlay_y)
        except (TypeError, ValueError):
            oy = 40
        return GameOverlayProfile(
            process_name=proc,
            display_name=disp,
            overlay_x=ox,
            overlay_y=oy,
            click_through=bool(self.click_through),
            enabled=bool(self.enabled),
            auto_activate=bool(self.auto_activate),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self.normalized())

    @classmethod
    def from_dict(cls, data: Any) -> Optional["GameOverlayProfile"]:
        if isinstance(data, cls):
            prof = data.normalized()
            return prof if prof.process_name else None
        if not isinstance(data, dict):
            return None
        proc = str(data.get("process_name") or "").strip()
        if not proc:
            return None
        return cls(
            process_name=proc,
            display_name=str(data.get("display_name") or "").strip(),
            overlay_x=data.get("overlay_x", 80),
            overlay_y=data.get("overlay_y", 40),
            click_through=bool(data.get("click_through", True)),
            enabled=bool(data.get("enabled", True)),
            auto_activate=bool(data.get("auto_activate", True)),
        ).normalized()


@dataclass
class AppSettings:
    """User preferences & window placement persisted across sessions."""

    identify_hotkey: str = DEFAULT_HOTKEY
    clickthrough_hotkey: str = DEFAULT_CLICKTHROUGH_HOTKEY
    overlay_hotkey: str = ""
    pause_hotkey: str = ""
    nudge_back_hotkey: str = ""
    nudge_fwd_hotkey: str = ""
    capture_duration: float = DEFAULT_CAPTURE_SECONDS
    audio_source: str = "system"  # "system" or "process" (also accepts legacy "discord")
    target_process: str = "Discord.exe"
    always_on_top: bool = False
    auto_spot: bool = False
    auto_media_sync: bool = True
    plain_auto_scroll: bool = True
    auto_game_overlay: bool = False
    game_profiles: list[dict[str, Any]] = field(default_factory=list)
    vocal_fallback_enabled: bool = True
    vocal_model_size: str = "small"  # "tiny", "base", "small"
    romanization_mode: str = "dual"  # "off", "dual", "replace"
    translation_target: str = "off"  # "off", "en", "es", "pt", "fr", "ja"
    normal_geometry: Optional[list[int]] = None  # [x, y, w, h]
    overlay_position: Optional[list[int]] = None  # [x, y]

    def get_game_profiles(self) -> list[GameOverlayProfile]:
        out: list[GameOverlayProfile] = []
        seen: set[str] = set()
        for item in self.game_profiles or []:
            prof = GameOverlayProfile.from_dict(item)
            if prof is None:
                continue
            key = prof.process_name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(prof)
        return out

    def set_game_profiles(self, profiles: Sequence[GameOverlayProfile]) -> None:
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in profiles:
            prof = GameOverlayProfile.from_dict(item)
            if prof is None:
                continue
            key = prof.process_name.lower()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(prof.to_dict())
        self.game_profiles = cleaned

    def normalized(self) -> "AppSettings":
        src = (self.audio_source or "system").strip().lower()
        if src == "discord":
            src = "process"
        if src not in ("system", "process"):
            src = "system"

        target_proc = (self.target_process or "Discord.exe").strip() or "Discord.exe"
        id_hk = (self.identify_hotkey or DEFAULT_HOTKEY).strip() or DEFAULT_HOTKEY
        ct_hk = (self.clickthrough_hotkey or "").strip()
        ov_hk = (self.overlay_hotkey or "").strip()
        pause_hk = (self.pause_hotkey or "").strip()
        nb_hk = (self.nudge_back_hotkey or "").strip()
        nf_hk = (self.nudge_fwd_hotkey or "").strip()

        model_size = (self.vocal_model_size or "small").strip().lower()
        if model_size not in ("tiny", "base", "small"):
            model_size = "small"

        rom_mode = (self.romanization_mode or "dual").strip().lower()
        if rom_mode not in ("off", "dual", "replace"):
            rom_mode = "dual"
        trans_target = normalize_translation_target(self.translation_target)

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

        norm_profiles = [p.to_dict() for p in self.get_game_profiles()]

        return AppSettings(
            identify_hotkey=id_hk,
            clickthrough_hotkey=ct_hk,
            overlay_hotkey=ov_hk,
            pause_hotkey=pause_hk,
            nudge_back_hotkey=nb_hk,
            nudge_fwd_hotkey=nf_hk,
            capture_duration=dur,
            audio_source=src,
            target_process=target_proc,
            always_on_top=bool(self.always_on_top),
            auto_spot=bool(self.auto_spot),
            auto_media_sync=bool(self.auto_media_sync),
            plain_auto_scroll=bool(self.plain_auto_scroll),
            auto_game_overlay=bool(self.auto_game_overlay),
            game_profiles=norm_profiles,
            vocal_fallback_enabled=bool(self.vocal_fallback_enabled),
            vocal_model_size=model_size,
            romanization_mode=rom_mode,
            translation_target=trans_target,
            normal_geometry=norm_geom,
            overlay_position=ov_pos,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self.normalized())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppSettings":
        if not isinstance(data, dict):
            return cls()
        raw_profiles = data.get("game_profiles")
        if not isinstance(raw_profiles, list):
            raw_profiles = []
        return cls(
            identify_hotkey=str(data.get("identify_hotkey", DEFAULT_HOTKEY)),
            clickthrough_hotkey=str(data.get("clickthrough_hotkey", DEFAULT_CLICKTHROUGH_HOTKEY)),
            overlay_hotkey=str(data.get("overlay_hotkey", "")),
            pause_hotkey=str(data.get("pause_hotkey", "")),
            nudge_back_hotkey=str(data.get("nudge_back_hotkey", "")),
            nudge_fwd_hotkey=str(data.get("nudge_fwd_hotkey", "")),
            capture_duration=data.get("capture_duration", DEFAULT_CAPTURE_SECONDS),
            audio_source=str(data.get("audio_source", "system")),
            target_process=str(data.get("target_process", "Discord.exe")),
            always_on_top=bool(data.get("always_on_top", False)),
            auto_spot=bool(data.get("auto_spot", False)),
            auto_media_sync=bool(data.get("auto_media_sync", True)),
            plain_auto_scroll=bool(data.get("plain_auto_scroll", True)),
            auto_game_overlay=bool(data.get("auto_game_overlay", False)),
            game_profiles=raw_profiles,
            vocal_fallback_enabled=bool(data.get("vocal_fallback_enabled", True)),
            vocal_model_size=str(data.get("vocal_model_size", "small")),
            romanization_mode=str(data.get("romanization_mode", "dual")),
            translation_target=str(data.get("translation_target", "off")),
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
