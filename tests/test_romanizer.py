"""Unit tests for offline lyrics romanization / pronunciation (JA, KO, ZH, Cyrillic, Latin)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.models import LyricLine, LyricsResult
from lyricslarper.romanizer import (
    detect_lyrics_script,
    has_non_latin_letters,
    normalize_romanization_mode,
    precompute_romanization,
    romanize_line,
    romanize_lines,
    unload_romanizer_caches,
)
from lyricslarper.settings import AppSettings, SettingsStore


class TestRomanizer:
    def test_latin_and_spanish_lines_untouched(self) -> None:
        assert has_non_latin_letters("Hello world, it's a sunny day!") is False
        assert has_non_latin_letters("¿Por qué me miras así, corazón? ¡Ánimo!") is False
        assert detect_lyrics_script(["Hello world", "Qué bonito día"]) is None
        assert romanize_lines(["Hello world", "Qué bonito día"]) == ["", ""]

    def test_japanese_romaji_including_all_kanji_line_in_jp_song(self) -> None:
        song = [
            "夜に駆ける",
            "沈むように溶けてゆくように",
            "Baby 君が好きだよ！",
            "夜空",  # all-Kanji line inside a Japanese song -> should still use Japanese romaji
            "Just English hook",
        ]
        assert detect_lyrics_script(song) == "ja"
        out = romanize_lines(song)
        assert "yoru" in out[0].lower()
        assert "shizumu" in out[1].lower()
        assert "baby" in out[2].lower() and "suki" in out[2].lower()
        # Song-level script hint keeps all-Kanji line in Japanese ("yozora"), not Chinese ("ye kong")
        assert "yozora" in out[3].lower()
        assert out[4] == ""

    def test_korean_romanization(self) -> None:
        song = ["안녕하세요", "종로에서 만나요", "Yeah baby"]
        assert detect_lyrics_script(song) == "ko"
        out = romanize_lines(song)
        assert "annyeonghaseyo" in out[0].lower()
        assert "jongnoeseo" in out[1].lower()
        assert out[2] == ""

    def test_chinese_pinyin(self) -> None:
        song = ["月亮代表我的心", "你问我爱你有多深"]
        assert detect_lyrics_script(song) == "zh"
        out = romanize_lines(song)
        assert "yue" in out[0].lower() and "xin" in out[0].lower()
        assert "ni" in out[1].lower() and "ai" in out[1].lower()

    def test_cyrillic_transliteration(self) -> None:
        assert detect_lyrics_script(["Привет мир"]) == "other"
        res = romanize_line("Привет мир")
        assert "privet" in res.lower()

    def test_mode_normalization_and_settings_persistence(self, tmp_path: Path) -> None:
        assert normalize_romanization_mode("dual") == "dual"
        assert normalize_romanization_mode("replace") == "replace"
        assert normalize_romanization_mode("off") == "off"
        assert normalize_romanization_mode("garbage") == "dual"

        store = SettingsStore(path=tmp_path / "settings.json")
        s = store.load()
        assert s.romanization_mode == "dual"
        s.romanization_mode = "replace"
        store.save(s)
        assert store.load().romanization_mode == "replace"
        assert AppSettings.from_dict({"romanization_mode": "invalid"}).romanization_mode == "dual"

    def test_precompute_and_unload_romanizer_cache(self) -> None:
        res = LyricsResult(
            synced_lines=[
                LyricLine(0.0, "夜に駆ける"),
                LyricLine(3.0, "夜に駆ける"),  # duplicate chorus line hits cache
            ],
            source="lrclib",
        )
        precompute_romanization(res)
        assert res.romanized_lines is not None
        assert len(res.romanized_lines) == 2
        assert res.romanized_lines[0] == res.romanized_lines[1]
        assert "yoru" in res.romanized_lines[0].lower()

        assert unload_romanizer_caches("test") is True
        # Reloads cleanly after unloading
        assert "yoru" in romanize_line("夜に駆ける").lower()
        unload_romanizer_caches("test_cleanup")
