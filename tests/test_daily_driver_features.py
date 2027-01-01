"""Unit tests for surround downmix, title normalization, settings, screen clamping, and icon generation."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.audio import (
    DEFAULT_SILENCE_RMS_THRESHOLD,
    LiveAudioRecorder,
    cleanup_wav_file,
    create_side_channel_wav,
    downmix_int16_to_stereo,
    list_running_audio_processes,
    normalize_float32_to_int16,
    normalize_pcm_int16,
)
from lyricslarper.game_profiles import compute_overlay_preset_position, match_game_profile
from lyricslarper.lyrics import (
    LyricsCache,
    LyricsCandidate,
    LyricsFetcher,
    build_music_search_urls,
    clean_artist_name,
    clean_track_title,
)
from lyricslarper.media_sync import (
    SmtcSessionInfo,
    compute_smtc_live_position,
    detect_smtc_seek_delta,
    is_same_smtc_track,
    parse_smtc_metadata,
    smtc_matches_track,
)
from lyricslarper.models import AudioSourceMode, LyricLine, LyricsResult, TrackInfo
from lyricslarper.nudge_store import NudgeStore
from lyricslarper.settings import AppSettings, GameOverlayProfile, SettingsStore, clamp_rect_to_screens
from lyricslarper.shortcuts import generate_app_icon


class TestSurroundDownmix:
    def test_mono_and_stereo_passthrough(self) -> None:
        raw = np.array([1000, -1000, 2000, -2000], dtype=np.int16).tobytes()
        out_mono, ch_mono = downmix_int16_to_stereo(raw, 1)
        assert ch_mono == 1
        assert out_mono == raw

        out_stereo, ch_stereo = downmix_int16_to_stereo(raw, 2)
        assert ch_stereo == 2
        assert out_stereo == raw

    def test_5_1_and_7_1_downmix_to_stereo(self) -> None:
        # 100 frames of 6-channel (5.1) audio
        frames_6 = np.full((100, 6), 8000, dtype=np.int16)
        out_6, ch_6 = downmix_int16_to_stereo(frames_6.tobytes(), 6)
        assert ch_6 == 2
        stereo_6 = np.frombuffer(out_6, dtype=np.int16).reshape(-1, 2)
        assert stereo_6.shape == (100, 2)
        assert np.all(stereo_6 > 5000)

        # 100 frames of 8-channel (7.1) near full-scale -> must not wrap/overflow
        frames_8 = np.full((100, 8), 32000, dtype=np.int16)
        out_8, ch_8 = downmix_int16_to_stereo(frames_8.tobytes(), 8)
        assert ch_8 == 2
        stereo_8 = np.frombuffer(out_8, dtype=np.int16).reshape(-1, 2)
        assert stereo_8.shape == (100, 2)
        assert np.all(stereo_8 > 25000)

    def test_empty_input_safe(self) -> None:
        out, ch = downmix_int16_to_stereo(b"", 8)
        assert out == b""
        assert ch == 8

    def test_peak_normalization_boosts_quiet_discord_audio_and_removes_dc(self) -> None:
        # Quiet -26 dBFS sine wave (~1600 peak) with a DC offset of +500
        t = np.linspace(0, 0.1, 4800, endpoint=False)
        quiet = (1600.0 * np.sin(2 * np.pi * 440.0 * t) + 500.0).astype(np.int16)
        norm_bytes, raw_rms, raw_peak, gain_db = normalize_pcm_int16(quiet.tobytes())
        norm_samples = np.frombuffer(norm_bytes, dtype=np.int16)

        assert raw_rms > 0.01
        assert raw_peak < 0.08
        assert gain_db > 15.0
        # Output should be cleanly boosted near -1 dBFS (~29000) without clipping and near zero mean
        assert int(np.max(np.abs(norm_samples))) > 25000
        assert abs(float(np.mean(norm_samples))) < 10.0

    def test_float32_normalization_recovers_1_percent_volume_and_ignores_loud_pings(self) -> None:
        # Simulate 1% Windows volume music (-50 dBFS, ~0.003 peak) in native float32
        t = np.linspace(0, 1.0, 48000, endpoint=False, dtype=np.float32)
        quiet_music = (0.003 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        # Inject a loud Discord/UI ping transient on 0.1% of samples (0.95 peak)
        quiet_music[:40] = 0.95

        out_bytes, raw_rms, raw_peak, gain_db = normalize_float32_to_int16(quiet_music, channels=1)
        out_i16 = np.frombuffer(out_bytes, dtype=np.int16)

        assert raw_rms > DEFAULT_SILENCE_RMS_THRESHOLD
        assert raw_peak >= 0.94
        # Loud ping must NOT squash the quiet music: gain should still exceed +40 dB
        assert gain_db > 40.0
        # The quiet music body (after the ping) should now be crisp full-scale (~25,000+)
        music_body_peak = int(np.max(np.abs(out_i16[100:])))
        assert music_body_peak > 24000
        # Soft-limiter keeps output cleanly within int16 range without wraparound
        assert int(np.max(np.abs(out_i16))) <= 32767

    def test_create_side_channel_wav_cancels_mono_voice_and_skips_mono_tracks(self, tmp_path: Path) -> None:
        import wave

        sr = 48000
        t = np.linspace(0, 0.25, sr // 4, endpoint=False, dtype=np.float32)
        # Loud mono Discord voice (identical on L & R) + stereo music (opposite phase on L & R)
        mono_voice = 0.65 * np.sin(2 * np.pi * 300.0 * t)
        stereo_music = 0.12 * np.sin(2 * np.pi * 880.0 * t)
        left = np.clip(mono_voice + stereo_music, -1.0, 1.0)
        right = np.clip(mono_voice - stereo_music, -1.0, 1.0)
        interleaved = (np.stack((left, right), axis=1).reshape(-1) * 32767.0).astype(np.int16)

        mix_wav = tmp_path / "discord_mix.wav"
        with wave.open(str(mix_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(interleaved.tobytes())

        side_path = create_side_channel_wav(str(mix_wav))
        assert side_path is not None
        try:
            with wave.open(side_path, "rb") as wf:
                assert wf.getnchannels() == 1
                assert wf.getframerate() == sr
                side_samples = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32)
            # Dominant frequency in L-R output must be the 880Hz stereo music, NOT the 300Hz mono voice
            spectrum = np.abs(np.fft.rfft(side_samples))
            freqs = np.fft.rfftfreq(side_samples.size, d=1.0 / sr)
            peak_freq = float(freqs[int(np.argmax(spectrum))])
            assert abs(peak_freq - 880.0) < 15.0
        finally:
            cleanup_wav_file(side_path)
        assert not Path(side_path).exists()

        # Pure mono stereo WAV (L == R) must return None (skip wasted retry)
        pure_mono = (np.stack((mono_voice, mono_voice), axis=1).reshape(-1) * 32767.0).astype(np.int16)
        mono_wav = tmp_path / "pure_mono.wav"
        with wave.open(str(mono_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pure_mono.tobytes())
        assert create_side_channel_wav(str(mono_wav)) is None

    def test_live_recorder_float32_side_wav_cancels_30db_louder_discord_over_quiet_browser(self) -> None:
        import wave

        sr = 48000
        t = np.linspace(0, 0.25, sr // 4, endpoint=False, dtype=np.float32)
        # Discord voice 30+ dB louder (0.50) than whisper-quiet stereo browser music (0.004)
        loud_discord = 0.50 * np.sin(2 * np.pi * 280.0 * t)
        quiet_music = 0.004 * np.sin(2 * np.pi * 880.0 * t)
        left = (loud_discord + quiet_music).astype(np.float32)
        right = (loud_discord - quiet_music).astype(np.float32)
        stereo_f32 = np.stack((left, right), axis=1).reshape(-1).astype(np.float32)

        rec = LiveAudioRecorder()
        rec._is_float32 = True
        rec._channels = 2
        rec._sample_rate = sr
        rec._chunks = [stereo_f32.tobytes()]

        side_path = rec.snapshot_side_wav(require_mono_dominance=True)
        assert side_path is not None
        try:
            with wave.open(side_path, "rb") as wf:
                samples = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32)
            # Dominant surviving signal must be the 880Hz quiet browser music, boosted cleanly!
            spectrum = np.abs(np.fft.rfft(samples))
            freqs = np.fft.rfftfreq(samples.size, d=1.0 / sr)
            peak_freq = float(freqs[int(np.argmax(spectrum))])
            assert abs(peak_freq - 880.0) < 15.0
            assert float(np.max(np.abs(samples))) > 20000.0
        finally:
            cleanup_wav_file(side_path)


class TestLyricsNormalizationAndSearch:
    def test_clean_track_title_strips_common_shazam_suffixes(self) -> None:
        assert clean_track_title("Blinding Lights (feat. Rosalía)") == "Blinding Lights"
        assert clean_track_title("Bohemian Rhapsody - Remastered 2011") == "Bohemian Rhapsody"
        assert clean_track_title("Time (2023 Remaster) [Official Audio]") == "Time"
        assert clean_track_title("One More Time - Radio Edit") == "One More Time"
        assert clean_track_title("Starboy ft. Daft Punk") == "Starboy"
        # Clean titles stay intact
        assert clean_track_title("Midnight City") == "Midnight City"

    def test_clean_artist_name(self) -> None:
        assert clean_artist_name("The Weeknd, Daft Punk") == "The Weeknd"
        assert clean_artist_name("Daft Punk feat. Pharrell Williams") == "Daft Punk"
        assert clean_artist_name("Simon & Garfunkel") == "Simon & Garfunkel"

    def test_music_search_urls_and_candidate_summary(self) -> None:
        track = TrackInfo(title="Midnight City", artist="M83")
        urls = build_music_search_urls(track)
        assert "open.spotify.com/search/M83+Midnight+City" in urls["spotify"]
        assert "youtube.com/results?search_query=M83+Midnight+City" in urls["youtube"]

        cand = LyricsCandidate(
            title="Midnight City",
            artist="M83",
            album="Hurry Up, We're Dreaming",
            duration_sec=243.0,
            result=LyricsResult(synced_lines=[LyricLine(1.0, "Waiting in a car")], source="lrclib"),
        )
        assert "[Synced]" in cand.summary_label
        assert "4:03" in cand.summary_label


class TestSettingsAndMultiMonitorClamping:
    def test_settings_persistence_and_legacy_migration(self, tmp_path: Path) -> None:
        store = SettingsStore(path=tmp_path / "settings.json")
        default_s = store.load()
        assert default_s.audio_source == "system"
        assert default_s.target_process == "Discord.exe"

        s = AppSettings(
            identify_hotkey="<ctrl>+<shift>+s",
            clickthrough_hotkey="<ctrl>+<shift>+t",
            capture_duration=20.0,  # clamps to 12.0
            audio_source="discord",  # migrates to "process"
            target_process="Spotify.exe",
            always_on_top=True,
            auto_spot=True,
            auto_media_sync=False,
            normal_geometry=[120, 140, 500, 620],
            overlay_position=[80, 90],
        )
        store.save(s)
        reloaded = store.load()
        assert reloaded.identify_hotkey == "<ctrl>+<shift>+s"
        assert reloaded.clickthrough_hotkey == "<ctrl>+<shift>+t"
        assert reloaded.capture_duration == 12.0
        assert reloaded.audio_source == "process"
        assert reloaded.target_process == "Spotify.exe"
        assert reloaded.always_on_top is True
        assert reloaded.auto_spot is True
        assert reloaded.auto_media_sync is False
        assert reloaded.normal_geometry == [120, 140, 500, 620]
        assert reloaded.overlay_position == [80, 90]

    def test_clamp_rect_to_screens_recovers_unplugged_monitor(self) -> None:
        primary = [(0, 0, 1920, 1080)]
        # Saved position was on an unplugged right monitor (x=2400)
        x, y, w, h = clamp_rect_to_screens(2400, 200, 460, 600, primary)
        assert 0 <= x <= 1920 - w
        assert 0 <= y <= 1080 - h
        assert (w, h) == (460, 600)

        # Oversized saved window gets clamped to fit screen
        x2, y2, w2, h2 = clamp_rect_to_screens(-100, -100, 3000, 2000, primary)
        assert (x2, y2, w2, h2) == (0, 0, 1920, 1080)


class TestShortcutsAndProcessList:
    def test_generate_app_icon_creates_valid_ico(self, tmp_path: Path) -> None:
        ico_path = generate_app_icon(tmp_path / "lyricslarper.ico")
        assert ico_path.exists()
        with Image.open(ico_path) as img:
            assert img.format == "ICO"
            assert img.size[0] >= 16

    def test_list_running_audio_processes_filters_system_noise(self) -> None:
        procs = list_running_audio_processes()
        assert len(procs) >= 1
        assert any(p.lower() == "discord.exe" for p in procs)
        lows = {p.lower() for p in procs}
        assert "svchost.exe" not in lows
        assert "csrss.exe" not in lows


class TestSmtcTrackMatching:
    def test_matches_same_song_on_spotify_and_youtube(self) -> None:
        track = TrackInfo(title="7 Years", artist="Lukas Graham")
        assert smtc_matches_track("7 Years", "Lukas Graham", track) is True
        assert smtc_matches_track("Lukas Graham - 7 Years [Official Music Video]", "Lukas Graham", track) is True

        spanish = TrackInfo(title="Un Siglo Sin Ti", artist="Chayanne")
        assert smtc_matches_track("Chayanne - Un Siglo Sin Ti (Vídeo Oficial)", "ChayanneVEVO", spanish) is True

    def test_ignores_unrelated_videos_and_short_title_false_positives(self) -> None:
        discord_track = TrackInfo(title="7 Years", artist="Lukas Graham")
        assert smtc_matches_track("I Built a Mega Base in Minecraft", "SomeYouTuber", discord_track) is False
        assert smtc_matches_track("", "", discord_track) is False

        # Short / single-word title requires artist overlap so unrelated videos can't pause it
        short_track = TrackInfo(title="Nights", artist="Frank Ocean")
        assert smtc_matches_track("100 Nights in Survival Mode", "GamerChannel", short_track) is False
        assert smtc_matches_track("Frank Ocean - Nights (Audio)", "YouTube", short_track) is True
        assert smtc_matches_track("Nights", "Frank Ocean", short_track) is True


class TestSmtcSeekTracking:
    def test_compute_smtc_live_position_advances_when_playing_and_freezes_when_paused(self) -> None:
        from datetime import datetime, timedelta, timezone

        t0 = datetime(2026, 12, 18, 16, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=12.5)

        # Playing: adds elapsed wall time since last_updated_utc
        pos = compute_smtc_live_position(
            position_sec=30.0, end_sec=240.0, last_updated_utc=t0, is_playing=True, now_utc=t1
        )
        assert pos == 42.5

        # Paused: does NOT advance with wall time
        pos_paused = compute_smtc_live_position(
            position_sec=30.0, end_sec=240.0, last_updated_utc=t0, is_playing=False, now_utc=t1
        )
        assert pos_paused == 30.0

        # Clamped to end_sec
        pos_clamped = compute_smtc_live_position(
            position_sec=235.0, end_sec=240.0, last_updated_utc=t0, is_playing=True, now_utc=t1
        )
        assert pos_clamped == 240.0

        # Empty/unsupported timeline returns None
        assert compute_smtc_live_position(0.0, 0.0, t0, True, t1) is None

    def test_detect_smtc_seek_delta_catches_skips_and_ignores_normal_jitter(self) -> None:
        # Continuous playback with tiny 0.2s jitter -> NOT a seek
        assert detect_smtc_seek_delta(30.0, 30.7, dt_sec=0.5, prev_playing=True, curr_playing=True) is None

        # Forward skip (+45s while playing)
        assert detect_smtc_seek_delta(30.0, 75.5, dt_sec=0.5, prev_playing=True, curr_playing=True) == 45.0

        # Backward rewind (-15s while playing)
        assert detect_smtc_seek_delta(60.0, 45.5, dt_sec=0.5, prev_playing=True, curr_playing=True) == -15.0

        # Play/pause transition with normal position inside [prev_pos, prev_pos + dt] -> NOT a seek
        assert detect_smtc_seek_delta(30.0, 30.3, dt_sec=0.5, prev_playing=True, curr_playing=False) is None

        # Scrubbing timeline while paused -> detected immediately
        assert detect_smtc_seek_delta(30.0, 120.0, dt_sec=0.5, prev_playing=False, curr_playing=False) == 90.0


class TestCollabCleaningCacheAndNudgeStore:
    def test_clean_artist_name_strips_parenthetical_ft_before_comma_split(self) -> None:
        assert (
            clean_artist_name("godtearz (SPAIN) (Ft. Bgsti, FRRER & Yvng Ceder)")
            == "godtearz (SPAIN)"
        )
        assert (
            clean_artist_name("Babo, Monoplug, DJ Miguel Soria (Ft. Big Man, Campa Valdez)")
            == "Babo"
        )
        assert clean_artist_name("Simon & Garfunkel") == "Simon & Garfunkel"

    def test_lyrics_cache_round_trip_and_fetcher_hit(self, tmp_path: Path) -> None:
        cache = LyricsCache(path=tmp_path / "lyrics_cache.json", max_entries=50)
        res = LyricsResult(
            synced_lines=[LyricLine(1.5, "Hello world"), LyricLine(4.0, "Second line")],
            source="LRCLIB",
        )
        cache.put("Promise (Remastered)", "Laufey feat. Orchestra", res, duration_sec=234.0)

        # Reload from disk in a fresh instance and verify normalized key match
        cache2 = LyricsCache(path=tmp_path / "lyrics_cache.json", max_entries=50)
        track = TrackInfo(title="Promise", artist="Laufey")
        fetcher = LyricsFetcher(cache=cache2)
        fetched = fetcher.fetch(track, use_cache=True)
        assert fetched.is_synced is True
        assert fetched.synced_lines[0].text == "Hello world"
        assert track.duration_sec == 234.0

    def test_nudge_store_persists_restores_and_clears_on_reset(self, tmp_path: Path) -> None:
        store = NudgeStore(path=tmp_path / "nudges.json")
        t1 = TrackInfo(title="Luv (Sic) (2023 Remaster)", artist="Shing02 feat. Nujabes")
        t1_clean = TrackInfo(title="Luv (Sic)", artist="Shing02")

        assert store.get(t1) == 0.0
        store.set(t1, -1.5)

        store2 = NudgeStore(path=tmp_path / "nudges.json")
        assert store2.get(t1_clean) == -1.5

        # Resetting to 0.0 removes entry cleanly
        store2.set(t1_clean, 0.0)
        store3 = NudgeStore(path=tmp_path / "nudges.json")
        assert store3.get(t1) == 0.0


class TestSmtcTrackSkipAutoDetection:
    def test_is_same_smtc_track_ignores_browser_badges_and_late_artist(self) -> None:
        # YouTube/browser notification badge increments must NOT look like a track skip
        assert is_same_smtc_track("(1) Lukas Graham - 7 Years", "YouTube", "(2) Lukas Graham - 7 Years", "YouTube") is True
        assert is_same_smtc_track("[3] Blinding Lights", "The Weeknd", "Blinding Lights", "The Weeknd") is True
        # Late artist population after title loads first
        assert is_same_smtc_track("7 Years", "", "7 Years", "Lukas Graham") is True
        # Genuine skip to another song
        assert is_same_smtc_track("7 Years", "Lukas Graham", "Mama Said", "Lukas Graham") is False
        # Same generic title but different artist
        assert is_same_smtc_track("Intro", "Artist A", "Intro", "Artist B") is False

    def _make_window_stub(self, *, auto_media_sync: bool = True, auto_spot: bool = False):
        from types import SimpleNamespace
        from lyricslarper.ui.main_window import MainWindow

        class FakeTimer:
            def __init__(self) -> None:
                self.active = False
                self.last_ms = None
                self.start_count = 0

            def start(self, ms: int = 0) -> None:
                self.active = True
                self.last_ms = ms
                self.start_count += 1

            def stop(self) -> None:
                self.active = False

            def isActive(self) -> bool:
                return self.active

        class FakeWorker:
            def __init__(self, running: bool = True) -> None:
                self._running = running
                self.cancelled = False

            def isRunning(self) -> bool:
                return self._running

            def request_cancel(self) -> None:
                self.cancelled = True

        statuses: list[str] = []
        triggered: list[bool] = []
        paused_states: list[bool] = []

        stub = SimpleNamespace(
            _demo_mode=False,
            _quitting=False,
            _settings=AppSettings(auto_media_sync=auto_media_sync, auto_spot=auto_spot),
            _source_mode=AudioSourceMode.SYSTEM,
            _current_track=TrackInfo(title="7 Years", artist="Lukas Graham"),
            _bound_smtc_app_id=None,
            _bound_smtc_track=None,
            _smtc_intro_offset=0.0,
            _last_drift_check_mono=0.0,
            _drift_streak=0,
            _drift_streak_sign=0,
            _pending_skip_track=None,
            _pending_skip_app_id=None,
            _pending_skip_waiting_play=False,
            _smtc_skip_retry_count=0,
            _smtc_skip_timer=FakeTimer(),
            _worker=None,
            _smtc_resolve_worker=None,
            _smtc_fallback_pending=False,
            _is_paused=False,
            _paused_at_time=0.0,
            _capture_started_at=1000.0,
            _user_nudge_sec=0.0,
            _auto_spot_cooldown_until=0.0,
            _media_observer=None,
            _set_status=lambda msg: statuses.append(msg),
            trigger_identify=lambda *a, **kw: triggered.append(True),
            _statuses=statuses,
            _triggered=triggered,
            _paused_states=paused_states,
            FakeWorker=FakeWorker,
        )

        def _set_sync_paused(paused: bool) -> None:
            stub._is_paused = paused
            paused_states.append(paused)

        stub.set_sync_paused = _set_sync_paused
        stub._smtc_matches_active_track = MainWindow._smtc_matches_active_track.__get__(stub)
        stub._on_smtc_track_changed = MainWindow._on_smtc_track_changed.__get__(stub)
        stub._on_smtc_playback_changed = MainWindow._on_smtc_playback_changed.__get__(stub)
        stub._execute_smtc_skip_identify = MainWindow._execute_smtc_skip_identify.__get__(stub)
        stub._on_smtc_seeked = MainWindow._on_smtc_seeked.__get__(stub)
        stub._check_smtc_soft_drift = MainWindow._check_smtc_soft_drift.__get__(stub)
        stub._find_single_playing_smtc_music_session = MainWindow._find_single_playing_smtc_music_session.__get__(stub)
        stub._current_playback_time = MainWindow._current_playback_time.__get__(stub)
        stub._on_sync_tick = lambda: None
        return stub

    def test_compact_alnum_matching_handles_punctuation_and_spacing_variants(self) -> None:
        assert smtc_matches_track("MAI", "Milo j", TrackInfo(title="M.A.I", artist="Milo j")) is True
        assert smtc_matches_track("Solifican 12", "Milo j", TrackInfo(title="Solifican12", artist="Milo j")) is True
        assert smtc_matches_track("DISPARA ***", "Nicki Nicole y Milo J", TrackInfo(title="Dispara", artist="Nicki Nicole & Milo j")) is True

    def test_bound_smtc_session_tracks_skip_even_with_album_video_title(self) -> None:
        win = self._make_window_stub(auto_media_sync=True, auto_spot=False)
        win._current_track = TrackInfo(title="Recordé", artist="Milo j")
        win._bound_smtc_app_id = "Helium.Browser"
        win._bound_smtc_track = ("La Vida Era Más Corta (Full Album)", "Milo J")

        # Pause on bound album video works even though title != "Recordé"
        win._on_smtc_playback_changed(False, "La Vida Era Más Corta (Full Album)", "Milo J", "Helium.Browser")
        assert win._is_paused is True

        # Skip from bound Helium session to next song triggers auto-spot
        win._on_smtc_track_changed(
            "DISPARA ***",
            "Nicki Nicole y Milo J",
            "La Vida Era Más Corta (Full Album)",
            "Milo J",
            True,
            "Helium.Browser",
        )
        assert win._smtc_skip_timer.isActive() is True
        assert win._pending_skip_track == ("DISPARA ***", "Nicki Nicole y Milo J")

    def test_smtc_skip_triggers_when_smtc_enabled_even_with_auto_spot_off(self) -> None:
        win = self._make_window_stub(auto_media_sync=True, auto_spot=False)
        win._on_smtc_track_changed("Mama Said", "Lukas Graham", "7 Years", "Lukas Graham", True)

        assert win._smtc_skip_timer.isActive() is True
        assert win._smtc_skip_timer.last_ms == 550
        assert win._pending_skip_track == ("Mama Said", "Lukas Graham")
        assert win._is_paused is True

        # Firing debounce triggers identification cleanly
        win._execute_smtc_skip_identify()
        assert len(win._triggered) == 1

    def test_parse_smtc_metadata_handles_youtube_topic_and_artist_dash_title(self) -> None:
        assert parse_smtc_metadata("(2) Lukas Graham - 7 Years [Official Music Video]", "YouTube") == (
            "7 Years",
            "Lukas Graham",
        )
        assert parse_smtc_metadata("Milagrosa", "Milo j - Topic") == ("Milagrosa", "Milo j")
        assert parse_smtc_metadata("No soy Eterno", "Bizarrap y Milo j") == (
            "No soy Eterno",
            "Bizarrap y Milo j",
        )

    def test_absolute_smtc_seek_never_drifts_and_zero_lands_on_zero(self) -> None:
        win = self._make_window_stub(auto_media_sync=True, auto_spot=False)
        win._current_track = TrackInfo(title="Milagrosa", artist="Milo j", duration_sec=175.0)
        win._smtc_intro_offset = 0.0

        # Simulate rapid chaotic scrubbing with drifted relative deltas, then jump to 0:00
        win._on_smtc_seeked(+107.5, 118.0, "Milagrosa", "Milo j")
        assert abs(win._current_playback_time() - 118.0) < 0.25

        # Even if relative delta (-68.3s) doesn't match 118.0s, absolute new_pos_sec=0.0 lands on 0:00!
        win._on_smtc_seeked(-68.3, 0.0, "Milagrosa", "Milo j")
        assert win._current_playback_time() < 0.25
        assert win._statuses[-1] == "Synced seek → 0:00"

        # Music video with a 15s intro offset: seeking video to 1:00 syncs lyrics to 0:45
        win._smtc_intro_offset = -15.0
        win._on_smtc_seeked(+60.0, 60.0, "Milagrosa", "Milo j")
        assert abs(win._current_playback_time() - 45.0) < 0.25
        assert win._statuses[-1] == "Synced seek → 0:45"

        # Restart-to-zero from 1.6s is caught even below the 2.0s normal threshold
        assert detect_smtc_seek_delta(1.6, 0.0, dt_sec=0.5, prev_playing=True, curr_playing=True) == -1.6

    def test_smtc_skip_ignores_unrelated_background_video(self) -> None:
        win = self._make_window_stub(auto_media_sync=True, auto_spot=False)
        win._on_smtc_track_changed(
            "Minecraft Episode 2", "GamerChannel", "Minecraft Episode 1", "GamerChannel", True
        )

        assert win._smtc_skip_timer.isActive() is False
        assert win._pending_skip_track is None
        assert win._is_paused is False

    def test_rapid_consecutive_skips_chain_and_cancel_stale_worker(self) -> None:
        win = self._make_window_stub(auto_media_sync=True, auto_spot=False)
        # Skip A -> B
        win._on_smtc_track_changed("Song B", "Artist B", "7 Years", "Lukas Graham", True)
        assert win._pending_skip_track == ("Song B", "Artist B")
        assert win._smtc_skip_timer.start_count == 1

        # Simulate worker already running for Song B when user skips B -> C
        stale_worker = win.FakeWorker(running=True)
        win._worker = stale_worker
        win._on_smtc_track_changed("Song C", "Artist C", "Song B", "Artist B", True)

        assert stale_worker.cancelled is True
        assert win._pending_skip_track == ("Song C", "Artist C")
        assert win._smtc_skip_timer.start_count == 2

        # If debounce fires while cancelled worker is still finishing, it retries instead of dropping
        win._execute_smtc_skip_identify()
        assert len(win._triggered) == 0
        assert win._smtc_skip_timer.last_ms == 250

        # Once worker finishes, next tick triggers identification
        win._worker = None
        win._execute_smtc_skip_identify()
        assert len(win._triggered) == 1

    def test_skip_while_paused_waits_until_play_resumes(self) -> None:
        win = self._make_window_stub(auto_media_sync=True, auto_spot=False)
        win._on_smtc_track_changed("Mama Said", "Lukas Graham", "7 Years", "Lukas Graham", False)

        assert win._smtc_skip_timer.isActive() is False
        assert win._pending_skip_waiting_play is True
        assert win._pending_skip_track == ("Mama Said", "Lukas Graham")

        # When user presses Play on Mama Said, detection arms automatically
        win._on_smtc_playback_changed(True, "Mama Said", "Lukas Graham")
        assert win._pending_skip_waiting_play is False
        assert win._smtc_skip_timer.isActive() is True

    def test_smtc_skip_disabled_when_both_smtc_and_auto_spot_off(self) -> None:
        win = self._make_window_stub(auto_media_sync=False, auto_spot=False)
        win._on_smtc_track_changed("Mama Said", "Lukas Graham", "7 Years", "Lukas Graham", True)
        assert win._smtc_skip_timer.isActive() is False
        assert win._pending_skip_track is None

    def test_lyrics_cache_unifies_spanish_y_and_persists_negative_miss(self, tmp_path: Path) -> None:
        cache = LyricsCache(path=tmp_path / "lyrics_cache.json")
        res = LyricsResult(synced_lines=[LyricLine(2.0, "No soy eterno")], source="lrclib")
        cache.put("No soy Eterno", "Bizarrap & Milo j", res, duration_sec=180.0)

        # Spanish "y" collab from SMTC hits the exact same cache key as Shazam's "&"
        hit = cache.get("No soy Eterno", "Bizarrap y Milo j")
        assert hit is not None
        assert hit[0].is_synced is True

        # 24h negative cache persists across reloads and avoids repeat 3.6s misses
        cache.put_miss("No Lo Vas A Entender", "Los Mesoneros")
        cache2 = LyricsCache(path=tmp_path / "lyrics_cache.json")
        neg = cache2.get("No Lo Vas A Entender", "Los Mesoneros")
        assert neg is not None
        assert neg[0].has_lyrics is False
        assert neg[0].source == "none"

    def test_single_playing_smtc_music_session_ignores_paused_and_untagged_videos(self) -> None:
        from types import SimpleNamespace

        win = self._make_window_stub(auto_media_sync=True, auto_spot=True)
        # Paused music session + playing untagged YouTube video (no album) -> returns None (safe for Discord)
        snaps = [
            SmtcSessionInfo("Helium", "Milagrosa", "Milo j", album="Milagrosa", is_playing=False, live_pos_sec=10.0, end_sec=140.0),
            SmtcSessionInfo("Chrome", "Minecraft Let's Play", "Gamer", album="", is_playing=True, live_pos_sec=50.0, end_sec=600.0),
        ]
        win._media_observer = SimpleNamespace(get_sessions_snapshot=lambda: snaps)
        assert win._find_single_playing_smtc_music_session() is None

        # Playing structured music session -> selected for instant 0-Shazam resolve!
        playing_song = SmtcSessionInfo("Helium", "Milagrosa", "Milo j", album="Milagrosa", is_playing=True, live_pos_sec=10.0, end_sec=140.0)
        win._media_observer = SimpleNamespace(get_sessions_snapshot=lambda: [playing_song])
        assert win._find_single_playing_smtc_music_session() is playing_song

    def test_first_play_auto_spot_triggers_when_idle_and_both_toggles_on(self) -> None:
        from types import SimpleNamespace

        win = self._make_window_stub(auto_media_sync=True, auto_spot=True)
        win._current_track = None
        info = SmtcSessionInfo("Helium", "Flaca", "Cultura Profética", album="En bucle", is_playing=True, live_pos_sec=1.2, end_sec=210.0)
        win._media_observer = SimpleNamespace(get_session_by_id=lambda aid: info if aid == "Helium" else None)

        win._on_smtc_playback_changed(True, "Flaca", "Cultura Profética", "Helium")
        assert win._smtc_skip_timer.isActive() is True
        assert win._pending_skip_app_id == "Helium"
        assert win._pending_skip_track == ("Flaca", "Cultura Profética")

    def test_unbound_track_does_not_lock_out_known_music_app_or_album_skip(self) -> None:
        from types import SimpleNamespace

        win = self._make_window_stub(auto_media_sync=True, auto_spot=True)
        win._current_track = TrackInfo(title="台风", artist="Renran")
        win._bound_smtc_app_id = None
        win._last_music_smtc_app_id = "Helium"

        # Unrelated media player without album is still ignored
        win._media_observer = SimpleNamespace(get_session_by_id=lambda _aid: None)
        win._on_smtc_track_changed("Anime Ep 12", "", "Anime Ep 11", "", True, "stremio-shell-ng.exe")
        assert win._smtc_skip_timer.isActive() is False

        # Known music app skipping to a new track recovers automatically instead of staying locked out
        win._on_smtc_track_changed(
            "There Is a Light That Never Goes Out",
            "The Smiths",
            "The Illest Villains",
            "Madvillain",
            True,
            "Helium",
        )
        assert win._smtc_skip_timer.isActive() is True
        assert win._pending_skip_track == ("There Is a Light That Never Goes Out", "The Smiths")

    def test_pause_mid_fallback_capture_cancels_worker_and_waits_for_play(self) -> None:
        cancelled: list[bool] = []

        class _FakeWorker:
            def isRunning(self) -> bool:
                return True

            def request_cancel(self) -> None:
                cancelled.append(True)

        win = self._make_window_stub(auto_media_sync=True, auto_spot=True)
        win._pending_skip_track = ("Eres Mi Vela", "Mauro")
        win._pending_skip_app_id = "Helium"
        win._smtc_fallback_pending = True
        win._worker = _FakeWorker()

        win._on_smtc_playback_changed(False, "Eres Mi Vela", "Mauro", "Helium")
        assert cancelled == [True]
        assert win._smtc_fallback_pending is False
        assert win._pending_skip_waiting_play is True
        assert win._smtc_skip_timer.isActive() is False

    def test_soft_drift_correction_fixes_buffering_drift_while_preserving_user_nudge(self) -> None:
        from types import SimpleNamespace

        win = self._make_window_stub(auto_media_sync=True, auto_spot=False)
        win._current_track = TrackInfo(title="Milagrosa", artist="Milo j", match_offset=0.0, duration_sec=140.0)
        win._bound_smtc_app_id = "Helium"
        win._bound_smtc_track = ("Milagrosa", "Milo j")
        win._smtc_intro_offset = 0.0
        win._capture_started_at = 1000.0
        win._user_nudge_sec = 0.5  # user nudged +0.5s manually

        # At t=1050.0, our clock thinks un-nudged base is 50.0s, but player buffered 1.1s (at 48.9s)
        info = SmtcSessionInfo("Helium", "Milagrosa", "Milo j", album="Milagrosa", is_playing=True, live_pos_sec=48.9, end_sec=140.0, pos_mono_ts=1050.0)
        win._media_observer = SimpleNamespace(get_session_by_id=lambda aid: info)

        # Tick 1: streak=1 (no jump yet, ignores single-tick jitter)
        win._check_smtc_soft_drift(1050.0)
        assert win._drift_streak == 1
        assert win._capture_started_at == 1000.0

        # Tick 2 (1s later, player at 49.9s vs our 51.0s -> still -1.1s drift): corrects silently!
        info.live_pos_sec = 49.9
        info.pos_mono_ts = 1051.0
        win._check_smtc_soft_drift(1051.0)
        assert win._drift_streak == 0
        # Un-nudged base is now locked to 49.9s, while manual +0.5s nudge stays untouched!
        assert abs((win._current_track.match_offset + (1051.0 - win._capture_started_at)) - 49.9) < 0.01
        assert win._user_nudge_sec == 0.5


class TestOptionalHotkeysAndGameProfiles:
    def test_optional_hotkeys_default_empty_and_persist_when_set(self, tmp_path: Path) -> None:
        store = SettingsStore(path=tmp_path / "settings.json")
        defaults = store.load()
        # Overlay, pause & nudge hotkeys must remain unset by default
        assert defaults.overlay_hotkey == ""
        assert defaults.pause_hotkey == ""
        assert defaults.nudge_back_hotkey == ""
        assert defaults.nudge_fwd_hotkey == ""
        assert defaults.auto_game_overlay is False
        assert defaults.get_game_profiles() == []

        defaults.overlay_hotkey = "<ctrl>+<alt>+o"
        defaults.pause_hotkey = "<ctrl>+<alt>+p"
        defaults.nudge_back_hotkey = "<ctrl>+<alt>+["
        defaults.nudge_fwd_hotkey = "<ctrl>+<alt>+]"
        defaults.auto_game_overlay = True
        defaults.set_game_profiles(
            [
                GameOverlayProfile("VALORANT-Win64-Shipping.exe", "Valorant", 120, 30, True),
                GameOverlayProfile("cs2.exe", "CS2", 1350, 900, False),
            ]
        )
        store.save(defaults)

        reloaded = store.load()
        assert reloaded.overlay_hotkey == "<ctrl>+<alt>+o"
        assert reloaded.pause_hotkey == "<ctrl>+<alt>+p"
        assert reloaded.nudge_back_hotkey == "<ctrl>+<alt>+["
        assert reloaded.nudge_fwd_hotkey == "<ctrl>+<alt>+]"
        assert reloaded.auto_game_overlay is True
        profs = reloaded.get_game_profiles()
        assert len(profs) == 2
        assert profs[0].label == "Valorant"
        assert (profs[0].overlay_x, profs[0].overlay_y) == (120, 30)
        assert profs[1].click_through is False

    def test_match_game_profile_and_preset_positions(self) -> None:
        profiles = [
            GameOverlayProfile("VALORANT-Win64-Shipping.exe", "Valorant", 100, 40, True, enabled=True),
            GameOverlayProfile("deadlock.exe", "Deadlock", 40, 900, True, enabled=False),
        ]
        assert match_game_profile("valorant-win64-shipping.exe", profiles) == profiles[0]
        assert match_game_profile("VALORANT-Win64-Shipping", profiles) == profiles[0]
        assert match_game_profile("deadlock.exe", profiles) is None
        assert match_game_profile("chrome.exe", profiles) is None

        tl = compute_overlay_preset_position("top-left", (0, 0, 1920, 1080))
        tc = compute_overlay_preset_position("top-center", (0, 0, 1920, 1080))
        br = compute_overlay_preset_position("bottom-right", (0, 0, 1920, 1080))
        assert tl == (28, 28)
        assert tc == (700, 28)
        assert br == (1372, 924)

    def test_auto_activate_flag_and_app_position_helpers(self, tmp_path: Path) -> None:
        from lyricslarper.game_profiles import derive_app_display_name, is_shell_process

        # Legacy dict without auto_activate defaults to True
        legacy = GameOverlayProfile.from_dict(
            {"process_name": "deadlock.exe", "overlay_x": 2026, "overlay_y": 105}
        )
        assert legacy is not None
        assert legacy.auto_activate is True

        # Position-only profile (auto_activate=False) persists & only matches when require_auto_activate=False
        store = SettingsStore(path=tmp_path / "settings.json")
        s = AppSettings()
        s.set_game_profiles(
            [
                GameOverlayProfile("deadlock.exe", "Deadlock", 2026, 105, True, auto_activate=True),
                GameOverlayProfile("chrome.exe", "Chrome", 1800, 60, False, auto_activate=False),
            ]
        )
        store.save(s)
        reloaded = store.load().get_game_profiles()
        assert reloaded[0].auto_activate is True
        assert reloaded[1].auto_activate is False

        assert match_game_profile("chrome.exe", reloaded, require_auto_activate=False) == reloaded[1]
        assert match_game_profile("chrome.exe", reloaded, require_auto_activate=True) is None
        assert match_game_profile("deadlock.exe", reloaded, require_auto_activate=True) == reloaded[0]

        assert derive_app_display_name("stremio-shell-ng.exe", "Stremio - Home") == "Stremio"
        assert derive_app_display_name("VALORANT-Win64-Shipping.exe") == "VALORANT"
        assert derive_app_display_name("my_indie_game.exe", "Hades II") == "Hades II"
        assert is_shell_process("StartMenuExperienceHost.exe") is True
        assert is_shell_process("explorer.exe") is True
        assert is_shell_process("deadlock.exe") is False

        # Multi-monitor clamping with portrait secondary (negative Y) and fullscreen bottom edge
        dual = [(0, 0, 2560, 1440), (2560, -665, 1440, 2560)]
        assert clamp_rect_to_screens(2026, 1300, 520, 128, dual) == (2026, 1300, 520, 128)
        assert clamp_rect_to_screens(2700, -400, 520, 128, dual) == (2700, -400, 520, 128)

    def test_instrumental_title_edition_cleaning_and_plain_auto_scroll_setting(
        self, tmp_path: Path
    ) -> None:
        from lyricslarper.lyrics import (
            clean_track_title,
            is_instrumental_title,
            strip_instrumental_marker,
        )

        # Edition cleaning strips 12" / Remaster / Extended noise without breaking instrumental titles
        assert clean_track_title('Gas Drawls (12" Version)') == "Gas Drawls"
        assert clean_track_title("Go With the Flow (Raw Rhymes)") == "Go With the Flow"
        assert clean_track_title("Dreams (2004 Remaster)") == "Dreams"
        assert clean_track_title("Song - Extended Mix") == "Song"

        # Instrumental detection catches explicit markers without false-positiving normal titles
        assert is_instrumental_title('Gas Drawls (12" Instrumental Version)') is True
        assert is_instrumental_title("Song [Off Vocal]") is True
        assert is_instrumental_title("Track - Instrumental") is True
        assert is_instrumental_title('Gas Drawls (12" Version)') is False
        assert is_instrumental_title("Instrumental") is False

        assert strip_instrumental_marker('Gas Drawls (12" Instrumental Version)') == "Gas Drawls"

        # plain_auto_scroll persists cleanly (defaults True)
        store = SettingsStore(path=tmp_path / "settings.json")
        s = AppSettings()
        assert s.plain_auto_scroll is True
        s.plain_auto_scroll = False
        store.save(s)
        assert store.load().plain_auto_scroll is False
