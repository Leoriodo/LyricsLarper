"""Unit tests for the free offline Vocal-to-Lyrics AI fallback, Genius parsing, and LRC auto-sync."""

from __future__ import annotations

import threading
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from lyricslarper.lyrics import LyricsFetcher
from lyricslarper.models import LyricLine, LyricsResult, TrackInfo
from lyricslarper.recognizer import (
    RecognitionConfig,
    ShazamRateLimitError,
    parse_shazam_response,
    recognize_with_fallback,
    record_shazam_call,
    record_shazam_rate_limit,
    reset_shazam_cooldown,
    should_skip_early_shazam_probe,
)
from lyricslarper.settings import AppSettings, SettingsStore
from lyricslarper.vocal_fallback import (
    TranscriptSegment,
    WordToken,
    _build_search_queries,
    _is_hallucination,
    _make_progress_tqdm_class,
    align_transcript_to_lrc,
    identify_by_vocals,
    normalize_lyrics_text,
    parse_genius_search_response,
    prepare_vocal_audio,
)


def test_normalize_lyrics_text_strips_accents_and_punctuation() -> None:
    assert normalize_lyrics_text("¡Si te he fallado, te pido perdón!") == (
        "si te he fallado te pido perdon"
    )
    assert normalize_lyrics_text("Round your city, round the clock...") == (
        "round your city round the clock"
    )


def test_parse_genius_search_response_prioritizes_lyric_hits_and_filters_translations() -> None:
    payload = {
        "response": {
            "sections": [
                {
                    "type": "top_hit",
                    "hits": [
                        {
                            "type": "artist",
                            "result": {"name": "Frank Ocean"},
                        }
                    ],
                },
                {
                    "type": "lyric",
                    "hits": [
                        {
                            "type": "song",
                            "result": {
                                "title": "Nights (Traducción al Español)",
                                "artist_names": "Genius Traducciones al Español",
                                "url": "https://genius.com/translation",
                            },
                        },
                        {
                            "type": "song",
                            "result": {
                                "title": "Nights",
                                "artist_names": "Frank Ocean",
                                "song_art_image_url": "https://images.genius.com/nights.jpg",
                                "url": "https://genius.com/Frank-ocean-nights-lyrics",
                            },
                        },
                        {
                            "type": "song",
                            "result": {
                                "title": "Nights (Remastered)",
                                "artist_names": "Frank Ocean",
                                "url": "https://genius.com/Frank-ocean-nights-remaster",
                            },
                        },
                    ],
                },
            ]
        }
    }
    tracks = parse_genius_search_response(payload)
    assert len(tracks) == 1
    assert tracks[0].title == "Nights"
    assert tracks[0].artist == "Frank Ocean"
    assert tracks[0].cover_art_url == "https://images.genius.com/nights.jpg"
    assert tracks[0].share_url == "https://genius.com/Frank-ocean-nights-lyrics"
    assert tracks[0].provider == "Vocal AI"


def test_align_transcript_to_lrc_computes_exact_capture_start_offset() -> None:
    synced_lines = [
        LyricLine(12.0, "Primera linea que no coincide"),
        LyricLine(45.5, "Si te he fallado te pido perdón"),
        LyricLine(49.2, "De la única forma que sé"),
        LyricLine(54.0, "Abriendo las puertas de mi corazón"),
    ]
    # Suppose the singer started that line 1.5s into our captured clip:
    segments = [
        TranscriptSegment(1.5, 5.1, "Si te he fallado te pido perdon"),
        TranscriptSegment(5.1, 8.0, "de la unica forma que se"),
    ]
    score, offset = align_transcript_to_lrc(segments, synced_lines)
    assert score >= 0.85
    # 45.5s (LRC line start) - 1.5s (clip offset) == 44.0s at capture_started_at
    assert offset == pytest.approx(44.0, abs=0.01)


def test_prepare_vocal_audio_downmixes_and_resamples_to_16khz_float32(tmp_path: Path) -> None:
    wav_file = tmp_path / "discord.wav"
    sr = 48000
    dur = 2.0
    t = np.linspace(0.0, dur, int(sr * dur), endpoint=False)
    # 1000 Hz vocal-band tone
    tone = (np.sin(2.0 * np.pi * 1000.0 * t) * 14000).astype(np.int16)
    stereo = np.column_stack([tone, tone]).ravel()

    with wave.open(str(wav_file), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())

    audio_16k = prepare_vocal_audio(str(wav_file), target_rate=16000)
    assert audio_16k.dtype == np.float32
    assert audio_16k.ndim == 1
    assert audio_16k.size == pytest.approx(32000, abs=200)
    assert float(np.max(np.abs(audio_16k))) == pytest.approx(0.9, abs=0.05)


def test_identify_by_vocals_verifies_and_autosyncs_with_lrclib() -> None:
    segs = [
        TranscriptSegment(1.0, 4.5, "Round your city round the clock"),
        TranscriptSegment(4.5, 7.5, "everybody needs you"),
    ]
    genius_hit = TrackInfo(
        title="Nights",
        artist="Frank Ocean",
        cover_art_url="https://images.genius.com/nights.jpg",
        share_url="https://genius.com/Frank-ocean-nights-lyrics",
        provider="Vocal AI",
    )
    lrc_result = LyricsResult(
        synced_lines=[
            LyricLine(5.0, "Intro line"),
            LyricLine(16.0, "Round your city, round the clock"),
            LyricLine(19.5, "Everybody needs you"),
        ],
        source="LRCLIB",
    )

    with (
        patch("lyricslarper.vocal_fallback.transcribe_vocals", return_value=segs),
        patch(
            "lyricslarper.vocal_fallback._search_genius_with_stats",
            return_value=[(genius_hit, 1_500_000)],
        ),
        patch("lyricslarper.vocal_fallback.LyricsFetcher._fetch_from_lrclib", return_value=lrc_result),
    ):
        track, pre_lyrics = identify_by_vocals("dummy.wav", model_size="base")

    assert track is not None
    assert track.title == "Nights"
    assert track.artist == "Frank Ocean"
    assert track.match_offset == pytest.approx(15.0, abs=0.05)  # 16.0 - 1.0
    assert pre_lyrics is lrc_result


def test_identify_by_vocals_rejects_unverified_or_stopword_only_wrong_songs() -> None:
    segs = [
        TranscriptSegment(0.0, 5.0, "I don't know how to do it but I'm not sure"),
    ]
    wrong_hit = TrackInfo(
        title="HOME",
        artist="midwxst",
        provider="Vocal AI",
    )
    unrelated_lrc = LyricsResult(
        synced_lines=[
            LyricLine(10.0, "I don't want to go back home tonight"),
            LyricLine(14.0, "Walking down the empty street alone"),
        ],
        source="LRCLIB",
    )

    with (
        patch("lyricslarper.vocal_fallback.transcribe_vocals", return_value=segs),
        patch(
            "lyricslarper.vocal_fallback._search_genius_with_stats",
            return_value=[(wrong_hit, 20_000)],
        ),
        patch("lyricslarper.vocal_fallback.LyricsFetcher._fetch_from_lrclib", return_value=unrelated_lrc),
    ):
        track, pre_lyrics = identify_by_vocals("dummy.wav", model_size="base")

    assert track is None
    assert pre_lyrics is None


def test_recognize_with_fallback_uses_vocal_ai_on_shazam_miss_and_rate_limit() -> None:
    cfg = RecognitionConfig(vocal_fallback_enabled=True, vocal_model_size="base")
    ai_track = TrackInfo(title="Nights", artist="Frank Ocean", match_offset=15.0, provider="Vocal AI")
    ai_lyrics = LyricsResult(synced_lines=[LyricLine(16.0, "Round your city")], source="LRCLIB")

    with (
        patch("lyricslarper.recognizer.is_whisper_available", return_value=True),
        patch("lyricslarper.recognizer.recognize_wav", return_value=None) as mock_shazam,
        patch("lyricslarper.recognizer.identify_by_vocals", return_value=(ai_track, ai_lyrics)) as mock_ai,
    ):
        track, pre_lyrics = recognize_with_fallback("dummy.wav", config=cfg)
        assert track is ai_track
        assert pre_lyrics is ai_lyrics
        mock_shazam.assert_called_once()
        mock_ai.assert_called_once()

    # Shazam 429 cleanly falls back to Vocal AI instead of crashing
    with (
        patch("lyricslarper.recognizer.is_whisper_available", return_value=True),
        patch("lyricslarper.recognizer.recognize_wav", side_effect=ShazamRateLimitError("429")),
        patch("lyricslarper.recognizer.identify_by_vocals", return_value=(ai_track, ai_lyrics)),
    ):
        track, _ = recognize_with_fallback("dummy.wav", config=cfg)
        assert track is ai_track

    # If Vocal AI is disabled and Shazam 429s, re-raise ShazamRateLimitError
    with patch("lyricslarper.recognizer.recognize_wav", side_effect=ShazamRateLimitError("429")):
        with pytest.raises(ShazamRateLimitError):
            recognize_with_fallback(
                "dummy.wav",
                config=RecognitionConfig(vocal_fallback_enabled=False),
            )


def test_recognize_with_fallback_honors_cancel_event() -> None:
    cancel = threading.Event()
    cancel.set()
    with patch("lyricslarper.recognizer.recognize_wav") as mock_shazam:
        assert recognize_with_fallback("dummy.wav", cancel_event=cancel) == (None, None)
        mock_shazam.assert_not_called()


def test_settings_store_persists_vocal_fallback_settings(tmp_path: Path) -> None:
    store = SettingsStore(path=tmp_path / "settings.json")
    assert AppSettings().vocal_model_size == "small"

    store.save(AppSettings(vocal_fallback_enabled=False, vocal_model_size="base"))

    loaded = store.load()
    assert loaded.vocal_fallback_enabled is False
    assert loaded.vocal_model_size == "base"

    # Invalid model size clamps safely back to "small"
    assert AppSettings(vocal_model_size="huge").normalized().vocal_model_size == "small"


def test_progress_tqdm_class_reports_byte_progress_without_console() -> None:
    events: list[tuple[float, float, float]] = []
    tqdm_cls = _make_progress_tqdm_class(lambda f, d, t: events.append((f, d, t)))

    total_bytes = 10 * 1024 * 1024  # 10 MB
    bar = tqdm_cls(total=total_bytes, unit="B", name="hf_dl")
    bar.update(5 * 1024 * 1024)
    bar.update(5 * 1024 * 1024)
    bar.close()

    assert events
    assert events[-1][0] == pytest.approx(1.0)
    assert events[-1][1] == pytest.approx(10.0, abs=0.05)
    assert events[-1][2] == pytest.approx(10.0, abs=0.05)


def test_whisper_hallucination_filter_rejects_repetition_loops() -> None:
    assert _is_hallucination("I'm sorry, I'm sorry, I'm sorry, I'm sorry, I'm sorry, I'm sorry") is True
    assert _is_hallucination("1 tbc 1 tbc 1 tbc 1 tbc") is True
    assert _is_hallucination("You're not there, give you my love") is False


def test_shazam_embedded_lyrics_extraction_and_fetcher_fallback() -> None:
    resp = {
        "matches": [{"offset": 24.5}],
        "track": {
            "title": "What Is Love",
            "subtitle": "Sagi Rei",
            "sections": [
                {"type": "SONG", "metadata": [{"title": "Album", "text": "Emotional Songs"}]},
                {"type": "LYRICS", "text": ["What is love", "Baby don't hurt me"]},
            ],
        },
    }
    track = parse_shazam_response(resp)
    assert track is not None
    assert "Baby don't hurt me" in track.embedded_lyrics

    fetcher = LyricsFetcher()
    with (
        patch.object(fetcher, "_fetch_from_lrclib", return_value=None),
        patch.object(fetcher, "_fetch_from_syncedlyrics", return_value=None),
        patch.object(fetcher, "_fetch_from_lyrics_ovh", return_value=None),
    ):
        res = fetcher.fetch(track, use_cache=False)
    assert res.source == "Shazam"
    assert "Baby don't hurt me" in res.plain_lyrics


def test_word_confidence_queries_drop_misheard_riptide_words() -> None:
    seg = TranscriptSegment(
        start_sec=0.0,
        end_sec=6.5,
        text="I was scared of fake girls and started conversations",
        words=(
            WordToken("I", 0.92, 0.0),
            WordToken("was", 0.90, 0.3),
            WordToken("scared", 0.88, 0.6),
            WordToken("of", 0.85, 1.0),
            WordToken("fake", 0.25, 1.3),
            WordToken("girls", 0.91, 1.7),
            WordToken("and", 0.82, 2.2),
            WordToken("started", 0.38, 2.6),
            WordToken("conversations", 0.94, 3.2),
        ),
    )
    queries = _build_search_queries([seg])
    assert queries[0] == "I was scared of girls and conversations"
    assert any("scared" in q and "girls" in q and "conversations" in q and "fake" not in q for q in queries)

    lrc_lines = [
        LyricLine(11.0, "I was scared of dentists and the dark"),
        LyricLine(15.2, "I was scared of pretty girls and starting conversations"),
        LyricLine(19.5, "Oh, all my friends are turning green"),
    ]
    score, offset = align_transcript_to_lrc([seg], lrc_lines)
    assert score >= 0.70
    assert offset == pytest.approx(15.2, abs=0.05)


def test_vocal_ai_promotes_canonical_original_over_cover_artist() -> None:
    segs = [
        TranscriptSegment(0.5, 4.0, "Soon we will be thirty years old"),
    ]
    cover_hit = TrackInfo(
        title="7 Years",
        artist="Cover Singer",
        cover_art_url="https://images.genius.com/cover.jpg",
        provider="Vocal AI",
    )
    original_hit = TrackInfo(
        title="7 Years",
        artist="Original Artist",
        cover_art_url="https://images.genius.com/original.jpg",
        provider="Vocal AI",
    )
    cover_lrc = LyricsResult(
        synced_lines=[LyricLine(120.0, "Soon we will be thirty years old")],
        source="LRCLIB",
    )
    original_lrc = LyricsResult(
        synced_lines=[LyricLine(124.5, "Soon we will be thirty years old")],
        source="LRCLIB",
    )

    def fake_genius(q: str, prefer_song_section: bool = False, **_kw):
        if prefer_song_section:
            return [(original_hit, 5_400_000), (cover_hit, 50_000)]
        return [(cover_hit, 50_000)]

    def fake_lrclib(_self, track: TrackInfo):
        return original_lrc if track.artist == "Original Artist" else cover_lrc

    with (
        patch("lyricslarper.vocal_fallback.transcribe_vocals", return_value=segs),
        patch("lyricslarper.vocal_fallback._search_genius_with_stats", side_effect=fake_genius),
        patch("lyricslarper.vocal_fallback.LyricsFetcher._fetch_from_lrclib", fake_lrclib),
    ):
        track, pre_lyrics = identify_by_vocals("dummy.wav", model_size="small")

    assert track is not None
    assert track.artist == "Original Artist"
    assert track.match_offset == pytest.approx(124.0, abs=0.05)
    assert pre_lyrics is original_lrc


def test_acoustic_cover_without_artist_lyrics_falls_back_to_clean_title() -> None:
    track = TrackInfo(title="7 Years (Acoustic)", artist="Obscure Cover Artist")
    title_lrc = LyricsResult(
        synced_lines=[LyricLine(10.0, "Once I was seven years old")],
        source="LRCLIB",
    )
    fetcher = LyricsFetcher()
    with (
        patch.object(fetcher, "_fetch_from_lrclib", return_value=None),
        patch.object(fetcher, "_fetch_from_syncedlyrics", return_value=None),
        patch.object(fetcher, "_fetch_from_lyrics_ovh", return_value=None),
        patch.object(fetcher, "_fetch_from_lrclib_title_only", return_value=title_lrc) as mock_title,
    ):
        res = fetcher.fetch(track, use_cache=False)
    assert res is title_lrc
    mock_title.assert_called_once_with("7 Years", None)


def test_recognize_with_fallback_uses_side_channel_before_vocal_ai(tmp_path: Path) -> None:
    side_tmp = tmp_path / "side_dummy.wav"
    side_tmp.write_bytes(b"RIFF")
    rescued = TrackInfo(title="Luv (Sic)", artist="Shing02", match_offset=32.0, provider="Shazam")

    with (
        patch("lyricslarper.recognizer.recognize_wav", side_effect=[None, rescued]) as mock_shazam,
        patch("lyricslarper.recognizer.create_side_channel_wav", return_value=str(side_tmp)),
        patch("lyricslarper.recognizer.identify_by_vocals") as mock_ai,
        patch("lyricslarper.recognizer.is_whisper_available", return_value=True),
    ):
        cfg = RecognitionConfig(vocal_fallback_enabled=True, vocal_model_size="small")
        track, pre = recognize_with_fallback("dummy.wav", config=cfg)

    assert track is rescued
    assert track.provider == "Shazam (L-R)"
    assert pre is None
    assert mock_shazam.call_count == 2
    mock_ai.assert_not_called()
    # Temp side WAV must always be cleaned up in finally
    assert not side_tmp.exists()


def test_recognize_with_fallback_skips_shazam_during_429_cooldown() -> None:
    ai_track = TrackInfo(title="Promise", artist="Laufey", match_offset=10.0, provider="Vocal AI")
    ai_lyrics = LyricsResult(synced_lines=[LyricLine(10.0, "I made a promise")], source="LRCLIB")

    record_shazam_rate_limit(20.0)
    try:
        with (
            patch("lyricslarper.recognizer.recognize_wav") as mock_shazam,
            patch("lyricslarper.recognizer.identify_by_vocals", return_value=(ai_track, ai_lyrics)) as mock_ai,
            patch("lyricslarper.recognizer.is_whisper_available", return_value=True),
        ):
            cfg = RecognitionConfig(vocal_fallback_enabled=True, vocal_model_size="small")
            track, pre = recognize_with_fallback("dummy.wav", config=cfg)

        assert track is ai_track
        assert pre is ai_lyrics
        mock_shazam.assert_not_called()
        mock_ai.assert_called_once()
    finally:
        reset_shazam_cooldown()


def test_generic_spanish_discord_chatter_cannot_false_match_song() -> None:
    segs = [
        TranscriptSegment(1.9, 3.2, "que lo que hacía es"),
        TranscriptSegment(3.6, 4.4, "nada, dejate"),
        TranscriptSegment(4.6, 5.5, "un poco"),
        TranscriptSegment(6.1, 7.0, "una vez"),
    ]
    lrc = [
        LyricLine(110.0, "Lo siento nena"),
        LyricLine(113.8, "que lo que hacía es nada"),
        LyricLine(117.0, "un poco una vez más"),
    ]
    score, _ = align_transcript_to_lrc(segs, lrc)
    assert score < 0.56


def test_shazam_budget_skips_4s_early_probe_after_two_recent_calls() -> None:
    reset_shazam_cooldown()
    try:
        assert should_skip_early_shazam_probe() is False
        record_shazam_call()
        assert should_skip_early_shazam_probe() is False
        record_shazam_call()
        assert should_skip_early_shazam_probe() is True
    finally:
        reset_shazam_cooldown()


def test_whisper_idle_unload_frees_cache_and_respects_active_users() -> None:
    import lyricslarper.vocal_fallback as vf

    vf.unload_whisper_models("test-reset")
    vf._MODEL_CACHE["small"] = object()
    vf._MODEL_ACTIVE_USERS = 1
    try:
        # Must NOT unload while a transcription is actively running
        assert vf.unload_whisper_models("busy-check") == 0
        assert "small" in vf._MODEL_CACHE
    finally:
        vf._MODEL_ACTIVE_USERS = 0

    assert vf.unload_whisper_models("idle-check") == 1
    assert vf._MODEL_CACHE == {}
