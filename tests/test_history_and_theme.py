"""Unit tests for persistent song history log and theme customization."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.history import HistoryEntry, HistoryStore
from lyricslarper.models import TrackInfo
from lyricslarper.theme import (
    THEME_PRESETS,
    ThemeConfig,
    ThemeStore,
    build_dynamic_theme_qss,
    compute_ui_scale,
    hex_to_rgb,
    normalize_font_family,
    normalize_hex_color,
)


class TestHistoryStore:
    def test_add_load_dedupe_and_order(self, tmp_path: Path) -> None:
        store = HistoryStore(path=tmp_path / "history.json", max_entries=5)
        t0 = datetime(2026, 12, 18, 2, 0, 0)

        track_a = TrackInfo(title="Midnight City", artist="M83", album="Hurry Up")
        track_b = TrackInfo(title="Resonance", artist="HOME", share_url="https://example.com/res")

        store.add(track_a, source="system", now=t0)
        # Immediate repeat within 20s deduplicates instead of creating a duplicate row
        store.add(track_a, source="system", now=t0 + timedelta(seconds=8))
        entries = store.load()
        assert len(entries) == 1
        assert entries[0].title == "Midnight City"

        # Different track appears at the top (newest first)
        store.add(track_b, source="discord", now=t0 + timedelta(seconds=15))
        entries = store.load()
        assert [e.title for e in entries] == ["Resonance", "Midnight City"]
        assert entries[0].source == "discord"
        assert entries[0].share_url == "https://example.com/res"

        # Same track after dedupe window records a new entry
        store.add(track_b, source="discord", now=t0 + timedelta(seconds=60))
        assert len(store.load()) == 3

    def test_max_entries_remove_clear_and_filter(self, tmp_path: Path) -> None:
        store = HistoryStore(path=tmp_path / "history.json", max_entries=3)
        base = datetime(2026, 12, 18, 3, 0, 0)

        for i in range(5):
            store.add(
                TrackInfo(title=f"Song {i}", artist=f"Artist {i}"),
                source="system" if i % 2 == 0 else "discord",
                now=base + timedelta(minutes=i),
            )

        entries = store.load()
        assert len(entries) == 3
        assert [e.title for e in entries] == ["Song 4", "Song 3", "Song 2"]

        filtered = HistoryStore.filter_entries(entries, "song 3")
        assert len(filtered) == 1
        assert filtered[0].title == "Song 3"

        by_source = HistoryStore.filter_entries(entries, "discord")
        assert [e.title for e in by_source] == ["Song 3"]

        remaining = store.remove_at(1)
        assert [e.title for e in remaining] == ["Song 4", "Song 2"]

        store.clear()
        assert store.load() == []

    def test_corrupt_json_degrades_gracefully(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "history.json"
        bad_file.write_text("{not valid json", encoding="utf-8")
        store = HistoryStore(path=bad_file)
        assert store.load() == []

    def test_entry_to_track_info(self) -> None:
        entry = HistoryEntry(
            title="Nightcall",
            artist="Kavinsky",
            album="OutRun",
            share_url="https://example.com/nc",
            identified_at="2026-12-18T02:10:00",
            source="system",
        )
        track = entry.to_track_info()
        assert track.display_name == "Kavinsky - Nightcall"
        assert track.album == "OutRun"
        assert track.share_url == "https://example.com/nc"
        assert entry.formatted_time != ""


class TestThemeStoreAndConfig:
    def test_defaults_clamping_and_persistence(self, tmp_path: Path) -> None:
        store = ThemeStore(path=tmp_path / "theme.json")
        default_cfg = store.load()
        assert default_cfg.preset == "midnight"
        assert default_cfg.background_opacity == 90
        assert default_cfg.lyric_font_size == 19
        assert default_cfg.lyric_font_family == ""
        assert default_cfg.lyric_text_color == "#FFFFFF"
        assert default_cfg.lyrics_only_transparent is False
        assert default_cfg.karaoke_sweep is True
        assert default_cfg.karaoke_color == ""

        custom = ThemeConfig(
            preset="aurora",
            accent_color="#ff55aa",
            background_opacity=150,  # should clamp to 100
            dynamic_cover_tint=False,
            lyric_font_size=10,  # should clamp to 15
            lyric_font_family="Georgia",
            lyric_text_color="#fde047",
            lyrics_only_transparent=True,
            karaoke_sweep=False,
            karaoke_color="#34d399",
        )
        store.save(custom)
        reloaded = store.load()
        assert reloaded.preset == "aurora"
        assert reloaded.accent_color == "#FF55AA"
        assert reloaded.background_opacity == 100
        assert reloaded.dynamic_cover_tint is False
        assert reloaded.lyric_font_size == 15
        assert reloaded.lyric_font_family == "Georgia"
        assert reloaded.lyric_text_color == "#FDE047"
        assert reloaded.lyrics_only_transparent is True
        assert reloaded.karaoke_sweep is False
        assert reloaded.karaoke_color == "#34D399"

    def test_invalid_preset_and_hex_fallback(self) -> None:
        cfg = ThemeConfig.from_dict(
            {
                "preset": "nonexistent",
                "accent_color": "not-a-hex",
                "background_opacity": 20,
                "lyric_font_size": 99,
            }
        )
        assert cfg.preset == "midnight"
        assert cfg.accent_color == THEME_PRESETS["midnight"].accent_hex
        assert cfg.background_opacity == 55
        assert cfg.lyric_font_size == 26
        assert normalize_hex_color("#a1b2c3") == "#A1B2C3"
        assert hex_to_rgb("#38BDF8") == (56, 189, 248)

    def test_dynamic_qss_contains_accent_and_font_size(self) -> None:
        cfg = ThemeConfig(
            preset="rose",
            accent_color="#F472B6",
            lyric_font_size=22,
            lyric_font_family="Cascadia Code",
            lyric_text_color="#FDE047",
            lyrics_only_transparent=True,
        )
        qss = build_dynamic_theme_qss(cfg)
        assert "rgba(244, 114, 182" in qss
        assert "font-size: 18px;" in qss
        assert 'font-family: "Cascadia Code";' in qss
        assert "rgba(253, 224, 71, 0.92)" in qss

    def test_font_family_sanitization_and_legacy_json(self) -> None:
        assert normalize_font_family('  "Consolas"; color: red; {} ') == "Consolas color: red"
        assert normalize_font_family("") == ""
        legacy = ThemeConfig.from_dict({"preset": "frost", "background_opacity": 80})
        assert legacy.lyric_font_family == ""
        assert legacy.lyric_text_color == "#FFFFFF"
        assert legacy.lyrics_only_transparent is False

    def test_responsive_ui_scale_and_scaled_qss(self) -> None:
        assert compute_ui_scale(490, 610) == 1.0
        assert 1.2 <= compute_ui_scale(800, 800) <= 1.35
        assert compute_ui_scale(1920, 1080) == 1.55
        qss_scaled = build_dynamic_theme_qss(ThemeConfig(), ui_scale=1.5)
        assert "#PanelHeading" in qss_scaled
        assert "font-size: 24px;" in qss_scaled
