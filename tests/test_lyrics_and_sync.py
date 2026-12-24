"""Unit tests for LRC parsing and real-time lyric synchronization math."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure src/ is importable when running pytest from workspace root
ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.lyrics import extract_lyrics_from_lrclib_payload, parse_lrc
from lyricslarper.models import (
    LyricLine,
    compute_nudge_for_target_time,
    compute_playback_time,
    find_active_line_index,
    format_timestamp,
)


class TestParseLRC:
    def test_standard_timestamps_and_sorting(self) -> None:
        raw = """
        [ti:Demo Track]
        [ar:Demo Artist]
        [00:12.50]Second line
        [00:05.00]First line
        [01:02.25]Third line
        """
        lines = parse_lrc(raw)
        assert lines == [
            LyricLine(5.0, "First line"),
            LyricLine(12.5, "Second line"),
            LyricLine(62.25, "Third line"),
        ]

    def test_timestamp_precision_variants(self) -> None:
        raw = "\n".join(
            [
                "[00:01]Integer seconds",
                "[00:02.5]Tenths",
                "[00:03.25]Hundredths",
                "[00:04.125]Milliseconds",
                "[00:05:50]Colon hundredths",
            ]
        )
        lines = parse_lrc(raw)
        assert [(l.time_sec, l.text) for l in lines] == [
            (1.0, "Integer seconds"),
            (2.5, "Tenths"),
            (3.25, "Hundredths"),
            (4.125, "Milliseconds"),
            (5.5, "Colon hundredths"),
        ]

    def test_multi_timestamp_line_expands_and_sorts(self) -> None:
        raw = """
        [00:10.00][01:00.50]Chorus line
        [00:30.00]Verse line
        """
        lines = parse_lrc(raw)
        assert lines == [
            LyricLine(10.0, "Chorus line"),
            LyricLine(30.0, "Verse line"),
            LyricLine(60.5, "Chorus line"),
        ]

    def test_offset_tag_shifts_timestamps_and_clamps_to_zero(self) -> None:
        raw = """
        [offset:+500]
        [00:00.20]Very early line
        [00:10.00]Later line
        """
        lines = parse_lrc(raw)
        assert lines == [
            LyricLine(0.0, "Very early line"),
            LyricLine(9.5, "Later line"),
        ]

    def test_negative_offset_delays_timestamps(self) -> None:
        raw = """
        [offset:-750]
        [00:10.00]Delayed line
        """
        lines = parse_lrc(raw)
        assert lines == [LyricLine(10.75, "Delayed line")]

    def test_ignores_metadata_and_malformed_lines(self) -> None:
        raw = """
        [ar:Artist Name]
        [al:Album Name]
        [by:LRC Editor]
        Not a lyric line at all
        [bad:timestamp]Still ignored
        [00:15.00]Valid lyric
        """
        lines = parse_lrc(raw)
        assert lines == [LyricLine(15.0, "Valid lyric")]

    def test_empty_input_and_consecutive_breaks(self) -> None:
        assert parse_lrc("") == []
        assert parse_lrc("   \n\t\n  ") == []

        raw = """
        [00:05.00]Line 1
        [00:08.00]
        [00:09.00]
        [00:12.00]Line 2
        """
        lines = parse_lrc(raw)
        assert lines == [
            LyricLine(5.0, "Line 1"),
            LyricLine(8.0, ""),
            LyricLine(12.0, "Line 2"),
        ]

    def test_lrclib_payload_extraction_and_plain_fallback(self) -> None:
        synced_payload = {
            "syncedLyrics": "[00:01.00]Hello\n[00:04.00]World",
            "plainLyrics": "Hello\nWorld",
            "instrumental": False,
        }
        res = extract_lyrics_from_lrclib_payload(synced_payload)
        assert res.is_synced is True
        assert res.has_lyrics is True
        assert len(res.synced_lines) == 2

        plain_payload = {
            "syncedLyrics": None,
            "plainLyrics": "Just plain lyrics\nLine two",
            "instrumental": False,
        }
        plain_res = extract_lyrics_from_lrclib_payload(plain_payload)
        assert plain_res.is_synced is False
        assert plain_res.has_lyrics is True
        assert "Just plain lyrics" in plain_res.plain_lyrics

        inst_payload = {
            "syncedLyrics": "",
            "plainLyrics": "",
            "instrumental": True,
        }
        inst_res = extract_lyrics_from_lrclib_payload(inst_payload)
        assert inst_res.instrumental is True
        assert inst_res.is_synced is False


class TestSyncTimingMath:
    def test_compute_playback_time(self) -> None:
        # Track was at 42.3s when capture started at monotonic t=1000.0
        # At t=1008.5 with +0.5s nudge -> 42.3 + 8.5 + 0.5 = 51.3
        pos = compute_playback_time(
            match_offset=42.3,
            capture_started_at=1000.0,
            now=1008.5,
            user_nudge_sec=0.5,
        )
        assert pos == pytest.approx(51.3)

    def test_compute_playback_time_negative_nudge(self) -> None:
        pos = compute_playback_time(
            match_offset=10.0,
            capture_started_at=500.0,
            now=505.25,
            user_nudge_sec=-1.5,
        )
        assert pos == pytest.approx(13.75)

    def test_find_active_line_index_boundaries(self) -> None:
        lines = [
            LyricLine(5.0, "Line A"),
            LyricLine(10.0, "Line B"),
            LyricLine(10.0, "Line B2"),
            LyricLine(18.5, "Line C"),
        ]
        assert find_active_line_index([], 5.0) == -1
        assert find_active_line_index(lines, 0.0) == -1
        assert find_active_line_index(lines, 4.999) == -1
        assert find_active_line_index(lines, 5.0) == 0
        assert find_active_line_index(lines, 9.99) == 0
        # Duplicate timestamp picks the latest line at that timestamp
        assert find_active_line_index(lines, 10.0) == 2
        assert find_active_line_index(lines, 18.49) == 2
        assert find_active_line_index(lines, 18.5) == 3
        assert find_active_line_index(lines, 999.0) == 3

    def test_click_to_resync_nudge_round_trip(self) -> None:
        match_offset = 25.0
        capture_started_at = 200.0
        now = 212.4  # un-nudged time = 37.4s
        clicked_line_time = 41.0

        new_nudge = compute_nudge_for_target_time(
            target_time=clicked_line_time,
            match_offset=match_offset,
            capture_started_at=capture_started_at,
            now=now,
        )
        assert new_nudge == pytest.approx(3.6)

        synced_pos = compute_playback_time(
            match_offset=match_offset,
            capture_started_at=capture_started_at,
            now=now,
            user_nudge_sec=new_nudge,
        )
        assert synced_pos == pytest.approx(clicked_line_time)

        # Two seconds later, playback has advanced 2.0s from clicked_line_time
        later_pos = compute_playback_time(
            match_offset=match_offset,
            capture_started_at=capture_started_at,
            now=now + 2.0,
            user_nudge_sec=new_nudge,
        )
        assert later_pos == pytest.approx(clicked_line_time + 2.0)

    def test_format_timestamp(self) -> None:
        assert format_timestamp(-5.0) == "0:00"
        assert format_timestamp(0.0) == "0:00"
        assert format_timestamp(5.8) == "0:05"
        assert format_timestamp(65.2) == "1:05"
        assert format_timestamp(600.0) == "10:00"


class TestLrclibTeaserRejection:
    def test_picks_full_album_track_over_85s_teaser_and_truncated_200s_entry(self) -> None:
        from lyricslarper.lyrics import _pick_best_lrclib_candidate

        teaser_lrc = "\n".join(f"[00:{i:02d}.00] Teaser line {i}" for i in range(1, 25)) + "\n[01:24.00] End"
        full_lrc = "\n".join(
            f"[{ (i * 3) // 60:02d}:{(i * 3) % 60:02d}.00] Full line {i}" for i in range(60)
        )

        candidates = [
            {"id": 1, "duration": 85.0, "syncedLyrics": teaser_lrc},
            {"id": 2, "duration": 200.8, "syncedLyrics": teaser_lrc},  # truncated lyrics tagged 200.8s!
            {"id": 3, "duration": 197.0, "syncedLyrics": full_lrc},
        ]

        # Both without duration (Shazam audio) and with duration=197s (SMTC), must pick id=3
        best_no_dur = _pick_best_lrclib_candidate(candidates, duration_sec=None)
        assert best_no_dur is not None and best_no_dur["id"] == 3

        best_with_dur = _pick_best_lrclib_candidate(candidates, duration_sec=197.0)
        assert best_with_dur is not None and best_with_dur["id"] == 3


class TestKaraokeProgress:
    def test_line_progress_interpolation_and_gap_cap(self) -> None:
        from lyricslarper.ui.lyrics_widget import compute_line_karaoke_progress

        lines = [
            LyricLine(10.0, "Short line"),
            LyricLine(14.0, "Before huge solo"),
            LyricLine(44.0, "After solo"),
        ]
        assert compute_line_karaoke_progress(lines, -1, 5.0) == 0.0
        assert compute_line_karaoke_progress(lines, 0, 10.0) == pytest.approx(0.0)
        assert compute_line_karaoke_progress(lines, 0, 12.0) == pytest.approx(0.5)
        assert compute_line_karaoke_progress(lines, 0, 14.0) == pytest.approx(1.0)
        # 30s gap should cap natural vocal sweep instead of crawling over 30s
        p_mid_solo = compute_line_karaoke_progress(lines, 1, 16.5)
        assert p_mid_solo > 0.5
        assert compute_line_karaoke_progress(lines, 1, 30.0) == pytest.approx(1.0)

    def test_enhanced_lrc_word_level_parsing_and_progress(self) -> None:
        from lyricslarper.lyrics import parse_lrc
        from lyricslarper.ui.lyrics_widget import compute_line_karaoke_progress

        lrc = (
            "[00:10.00] <00:10.00>You <00:11.00>are <00:11.50>the <00:12.00>light\n"
            "[00:15.00] Next line\n"
        )
        lines = parse_lrc(lrc)
        assert len(lines) == 2
        assert lines[0].text == "You are the light"
        assert len(lines[0].words) == 4
        assert lines[0].words[0].time_sec == pytest.approx(10.0)
        assert lines[0].words[3].time_sec == pytest.approx(12.0)

        # At t=11.0s, "You " (4 chars) finished out of 17 total chars (~23.5%),
        # whereas naive line interpolation over 5s would only be 20%.
        p_at_11 = compute_line_karaoke_progress(lines, 0, 11.0)
        p_at_12 = compute_line_karaoke_progress(lines, 0, 12.0)
        assert 0.20 < p_at_11 < 0.30
        assert p_at_12 > 0.65
        assert compute_line_karaoke_progress(lines, 0, 15.0) == pytest.approx(1.0)
