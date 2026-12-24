"""Customizable theme presets, accent colors, opacity, font sizing, and persistence."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from .history import get_app_data_dir

logger = logging.getLogger(__name__)

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_UNSAFE_FONT_CHARS_RE = re.compile(r"""["';{}\r\n\\]""")


@dataclass(frozen=True)
class ThemePreset:
    """Built-in visual theme definition."""

    key: str
    name: str
    base_rgb: tuple[int, int, int]
    primary_rgb: tuple[int, int, int]
    secondary_rgb: tuple[int, int, int]
    accent_hex: str


THEME_PRESETS: dict[str, ThemePreset] = {
    "midnight": ThemePreset(
        key="midnight",
        name="Midnight Glass",
        base_rgb=(11, 15, 28),
        primary_rgb=(24, 58, 96),
        secondary_rgb=(36, 26, 72),
        accent_hex="#38BDF8",
    ),
    "obsidian": ThemePreset(
        key="obsidian",
        name="Obsidian AMOLED",
        base_rgb=(8, 8, 12),
        primary_rgb=(34, 24, 56),
        secondary_rgb=(16, 14, 26),
        accent_hex="#A78BFA",
    ),
    "aurora": ThemePreset(
        key="aurora",
        name="Aurora Emerald",
        base_rgb=(8, 20, 22),
        primary_rgb=(14, 76, 68),
        secondary_rgb=(18, 42, 62),
        accent_hex="#34D399",
    ),
    "sunset": ThemePreset(
        key="sunset",
        name="Sunset Ember",
        base_rgb=(22, 12, 18),
        primary_rgb=(104, 38, 48),
        secondary_rgb=(66, 24, 56),
        accent_hex="#FB923C",
    ),
    "frost": ThemePreset(
        key="frost",
        name="Nordic Frost",
        base_rgb=(15, 22, 34),
        primary_rgb=(40, 66, 98),
        secondary_rgb=(28, 42, 70),
        accent_hex="#60A5FA",
    ),
    "rose": ThemePreset(
        key="rose",
        name="Velvet Rose",
        base_rgb=(22, 12, 20),
        primary_rgb=(96, 28, 66),
        secondary_rgb=(48, 20, 44),
        accent_hex="#F472B6",
    ),
}

ACCENT_SWATCHES: list[str] = [
    "#38BDF8",  # Sky
    "#A78BFA",  # Violet
    "#34D399",  # Emerald
    "#FB923C",  # Amber-Coral
    "#F472B6",  # Rose
    "#FACC15",  # Gold
    "#60A5FA",  # Cobalt
    "#F87171",  # Crimson
]

LYRIC_COLOR_SWATCHES: list[str] = [
    "#FFFFFF",  # Pure White
    "#FDE047",  # Warm Yellow
    "#38BDF8",  # Sky Cyan
    "#A78BFA",  # Soft Violet
    "#34D399",  # Mint Green
    "#FB923C",  # Coral Orange
    "#F472B6",  # Neon Pink
    "#111827",  # Charcoal Dark
]

KARAOKE_COLOR_SWATCHES: list[str] = [
    "#38BDF8",  # Sky Cyan
    "#F472B6",  # Neon Pink
    "#FDE047",  # Warm Gold
    "#34D399",  # Mint Green
    "#A78BFA",  # Soft Violet
    "#FFFFFF",  # Pure White
]


def normalize_hex_color(value: str, fallback: str = "#38BDF8") -> str:
    cleaned = (value or "").strip()
    if _HEX_COLOR_RE.match(cleaned):
        return cleaned.upper()
    return fallback.upper()


def normalize_optional_hex_color(value: str) -> str:
    """Validate an optional #RRGGBB hex color, returning '' for empty/invalid (Auto)."""
    cleaned = (value or "").strip()
    if _HEX_COLOR_RE.match(cleaned):
        return cleaned.upper()
    return ""


def normalize_font_family(value: str) -> str:
    """Sanitize a user-selected font family name for safe Qt/QSS use (empty = system default)."""
    cleaned = _UNSAFE_FONT_CHARS_RE.sub("", str(value or "")).strip()
    if len(cleaned) > 80:
        cleaned = cleaned[:80].strip()
    return cleaned


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = normalize_hex_color(hex_color)
    return (
        int(cleaned[1:3], 16),
        int(cleaned[3:5], 16),
        int(cleaned[5:7], 16),
    )


@dataclass
class ThemeConfig:
    """User-customizable appearance settings."""

    preset: str = "midnight"
    accent_color: str = "#38BDF8"
    background_opacity: int = 90
    dynamic_cover_tint: bool = True
    lyric_font_size: int = 19
    lyric_font_family: str = ""
    lyric_text_color: str = "#FFFFFF"
    lyrics_only_transparent: bool = False
    karaoke_sweep: bool = True
    karaoke_color: str = ""  # "" = match theme accent color

    def normalized(self) -> "ThemeConfig":
        preset_key = self.preset if self.preset in THEME_PRESETS else "midnight"
        preset_obj = THEME_PRESETS[preset_key]
        return ThemeConfig(
            preset=preset_key,
            accent_color=normalize_hex_color(self.accent_color, preset_obj.accent_hex),
            background_opacity=max(55, min(100, int(self.background_opacity))),
            dynamic_cover_tint=bool(self.dynamic_cover_tint),
            lyric_font_size=max(15, min(26, int(self.lyric_font_size))),
            lyric_font_family=normalize_font_family(self.lyric_font_family),
            lyric_text_color=normalize_hex_color(self.lyric_text_color, "#FFFFFF"),
            lyrics_only_transparent=bool(self.lyrics_only_transparent),
            karaoke_sweep=bool(self.karaoke_sweep),
            karaoke_color=normalize_optional_hex_color(self.karaoke_color),
        )

    @property
    def preset_obj(self) -> ThemePreset:
        return THEME_PRESETS.get(self.preset, THEME_PRESETS["midnight"])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self.normalized())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ThemeConfig":
        if not isinstance(data, dict):
            return cls()
        preset_key = str(data.get("preset") or "midnight")
        if preset_key not in THEME_PRESETS:
            preset_key = "midnight"
        default_accent = THEME_PRESETS[preset_key].accent_hex
        try:
            opacity = int(data.get("background_opacity", 90))
        except (TypeError, ValueError):
            opacity = 90
        try:
            font_size = int(data.get("lyric_font_size", 19))
        except (TypeError, ValueError):
            font_size = 19
        return cls(
            preset=preset_key,
            accent_color=normalize_hex_color(str(data.get("accent_color") or default_accent), default_accent),
            background_opacity=opacity,
            dynamic_cover_tint=bool(data.get("dynamic_cover_tint", True)),
            lyric_font_size=font_size,
            lyric_font_family=normalize_font_family(str(data.get("lyric_font_family") or "")),
            lyric_text_color=normalize_hex_color(str(data.get("lyric_text_color") or "#FFFFFF"), "#FFFFFF"),
            lyrics_only_transparent=bool(data.get("lyrics_only_transparent", False)),
            karaoke_sweep=bool(data.get("karaoke_sweep", True)),
            karaoke_color=normalize_optional_hex_color(str(data.get("karaoke_color") or "")),
        ).normalized()


def compute_ui_scale(width: int, height: int) -> float:
    """Compute a smooth, quantized UI scale factor (1.00..1.55) from window size."""
    raw = min(max(1, int(width)) / 500.0, max(1, int(height)) / 620.0)
    clamped = max(1.0, min(1.55, raw))
    return round(clamped * 20.0) / 20.0


def build_dynamic_theme_qss(config: ThemeConfig, ui_scale: float = 1.0) -> str:
    """Generate dynamic QSS rules applying the chosen accent color, lyric sizing, and responsive scale."""
    cfg = config.normalized()
    scale = max(1.0, min(1.6, float(ui_scale)))
    r, g, b = hex_to_rgb(cfg.accent_color)
    tr, tg, tb = hex_to_rgb(cfg.lyric_text_color)
    plain_font_rule = (
        f'    font-family: "{cfg.lyric_font_family}";\n' if cfg.lyric_font_family else ""
    )

    def sp(px: float) -> int:
        return max(1, int(round(px * scale)))

    scaled_block = ""
    if scale > 1.01:
        btn_h = sp(34)
        scaled_block = f"""
QWidget {{
    font-size: {sp(13)}px;
}}

#AppTitle {{
    font-size: {sp(13)}px;
}}

QPushButton#SourcePillBtn {{
    font-size: {sp(11)}px;
    padding: {sp(4)}px {sp(10)}px;
    border-radius: {sp(12)}px;
}}

#TrackTitle {{
    font-size: {sp(16)}px;
}}

#TrackArtist {{
    font-size: {sp(13)}px;
}}

#TrackAlbum {{
    font-size: {sp(11)}px;
}}

QPushButton#IdentifyBtn, QPushButton#CancelBtn {{
    font-size: {sp(12)}px;
    min-height: {btn_h}px;
    max-height: {btn_h}px;
    border-radius: {btn_h // 2}px;
    padding: 0px {sp(15)}px;
}}

#TimerLabel {{
    font-size: {sp(12)}px;
}}

#StatusLabel {{
    font-size: {sp(11)}px;
}}

QPushButton#NudgeBtn, QPushButton#OffsetBadgeBtn {{
    font-size: {sp(11)}px;
    padding: {sp(4)}px {sp(8)}px;
}}

#PanelHeading {{
    font-size: {sp(16)}px;
}}

#SettingsCardTitle {{
    font-size: {sp(10.5)}px;
}}

#SettingSectionLabel, #SettingValueLabel, #SettingRowTitle {{
    font-size: {sp(12.5)}px;
}}

#SettingRowSub, #SettingHintLabel {{
    font-size: {sp(11)}px;
}}

QPushButton#SegmentedTabBtn {{
    font-size: {sp(12.5)}px;
    padding: {sp(7)}px {sp(10)}px;
}}

QPushButton#ActionBtn {{
    font-size: {sp(12)}px;
    padding: {sp(7)}px {sp(14)}px;
    border-radius: {sp(13)}px;
}}

QPushButton#HistoryMiniBtn {{
    font-size: {sp(11.5)}px;
    padding: {sp(5)}px {sp(11)}px;
}}

QComboBox#SettingsCombo, QLineEdit#HistorySearchInput {{
    font-size: {sp(12)}px;
    padding: {sp(7)}px {sp(12)}px;
}}

QPushButton#HotkeyCaptureBtn {{
    font-size: {sp(11.5)}px;
    padding: {sp(6)}px {sp(12)}px;
}}

QPushButton#CollapseToggleBtn {{
    font-size: {sp(11.5)}px;
    padding: {sp(5)}px {sp(8)}px;
}}

#HistoryItemTitle {{
    font-size: {sp(13.5)}px;
}}

#HistoryItemMeta {{
    font-size: {sp(12)}px;
}}

#HistoryItemTime {{
    font-size: {sp(11)}px;
}}

#HistorySourceBadge {{
    font-size: {sp(10.5)}px;
    padding: {sp(3)}px {sp(9)}px;
}}
"""

    return f"""
QPushButton#IdentifyBtn {{
    background-color: rgba({r}, {g}, {b}, 0.30);
    color: #FFFFFF;
    border: none;
}}

QPushButton#IdentifyBtn:hover {{
    background-color: rgba({r}, {g}, {b}, 0.48);
}}

QPushButton#OffsetBadgeBtn {{
    color: rgba({r}, {g}, {b}, 0.95);
}}

QPlainTextEdit#PlainLyricsView {{
    color: rgba({tr}, {tg}, {tb}, 0.92);
    selection-background-color: rgba({r}, {g}, {b}, 0.35);
    font-size: {sp(max(12, cfg.lyric_font_size - 4))}px;
{plain_font_rule}}}

#OverlayTrackMeta {{
    color: rgba({r}, {g}, {b}, 0.90);
}}

QSlider::sub-page:horizontal {{
    background: rgba({r}, {g}, {b}, 0.78);
    border-radius: 3px;
}}

QSlider::handle:horizontal {{
    background: rgb({r}, {g}, {b});
    border: 2px solid #FFFFFF;
    width: {sp(14)}px;
    height: {sp(14)}px;
    margin: -{sp(5)}px 0;
    border-radius: {sp(7)}px;
}}

QLineEdit#HistorySearchInput:focus {{
    border: 1px solid rgba({r}, {g}, {b}, 0.75);
}}

QPushButton#SegmentedTabBtn:checked {{
    background-color: rgba({r}, {g}, {b}, 0.24);
    color: #FFFFFF;
}}

QPushButton#HotkeyCaptureBtn[recording="true"] {{
    background-color: rgba({r}, {g}, {b}, 0.22);
    border: 1px solid rgba({r}, {g}, {b}, 0.85);
    color: #FFFFFF;
}}
{scaled_block}
"""


class ThemeStore:
    """JSON-backed persistence for user theme settings."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else (get_app_data_dir() / "theme.json")

    def load(self) -> ThemeConfig:
        if not self.path.exists():
            return ThemeConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return ThemeConfig.from_dict(raw)
        except Exception as exc:
            logger.warning("Failed to load theme config from %s: %s", self.path, exc)
            return ThemeConfig()

    def save(self, config: ThemeConfig) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(config.normalized().to_dict(), indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.path)
        except Exception as exc:
            logger.warning("Failed to save theme config to %s: %s", self.path, exc)
