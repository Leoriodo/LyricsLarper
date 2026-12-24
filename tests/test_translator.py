"""Unit tests for cached lyrics translation, deduplication, and same-language auto-skip."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.settings import AppSettings, SettingsStore
from lyricslarper.translator import (
    TranslationCache,
    normalize_translation_target,
    translate_lines,
)


class TestTranslator:
    def test_target_normalization_and_settings_persistence(self, tmp_path: Path) -> None:
        assert normalize_translation_target("off") == "off"
        assert normalize_translation_target("EN") == "en"
        assert normalize_translation_target("es") == "es"
        assert normalize_translation_target("zz_invalid") == "off"

        store = SettingsStore(path=tmp_path / "settings.json")
        s = store.load()
        assert s.translation_target == "off"
        s.translation_target = "en"
        store.save(s)
        assert store.load().translation_target == "en"
        assert AppSettings.from_dict({"translation_target": "bogus"}).translation_target == "off"

    def test_dedupes_chorus_caches_to_disk_and_skips_same_language(self, tmp_path: Path) -> None:
        cache = TranslationCache(path=tmp_path / "trans.json")
        lines = ["夜に駆ける", "さよなら", "夜に駆ける", ""]

        with patch(
            "lyricslarper.translator._translate_batch_http",
            return_value=(["Racing into the night", "Goodbye"], "ja"),
        ) as mock_http:
            res1 = translate_lines(lines, "en", cache=cache)
            assert res1 == ["Racing into the night", "Goodbye", "Racing into the night", ""]
            # Only 2 unique non-empty lines should have been sent over HTTP
            assert mock_http.call_args[0][0] == ["夜に駆ける", "さよなら"]
            assert mock_http.call_count == 1

            # Second call hits disk cache (0 HTTP calls)
            cache2 = TranslationCache(path=tmp_path / "trans.json")
            res2 = translate_lines(lines, "en", cache=cache2)
            assert res2 == res1
            assert mock_http.call_count == 1

        # Same-language skip: English song when target is "en" -> returns empty lines
        en_lines = ["Hello world", "Sing along"]
        with patch(
            "lyricslarper.translator._translate_batch_http",
            return_value=(["Hello world", "Sing along"], "en"),
        ):
            res_en = translate_lines(en_lines, "en", cache=cache)
            assert res_en == ["", ""]
