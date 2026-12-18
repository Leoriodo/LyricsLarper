"""Desktop WASAPI loopback capture (PyAudioWPatch) and optional per-process capture (proc-tap)."""

from __future__ import annotations

import importlib.util
import logging
import os
import tempfile
import threading
import time
import wave
from typing import Callable, Optional

import numpy as np
import psutil

from .models import AudioSourceMode, CaptureResult

logger = logging.getLogger(__name__)

# Normalized [0.0..1.0] RMS threshold below which audio is treated as silence
DEFAULT_SILENCE_RMS_THRESHOLD = 0.002

# Popular media/comms apps surfaced at the top of the process picker
_PRIORITY_AUDIO_APPS = [
    "Discord.exe",
    "DiscordPTB.exe",
    "DiscordCanary.exe",
    "Spotify.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vlc.exe",
    "AppleMusic.exe",
    "TIDAL.exe",
    "foobar2000.exe",
    "YouTube Music.exe",
]

_IGNORED_SYSTEM_PROCS = {
    "system",
    "system idle process",
    "registry",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "fontdrvhost.exe",
    "dwm.exe",
    "conhost.exe",
    "sihost.exe",
    "taskhostw.exe",
    "ctfmon.exe",
    "runtimebroker.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "textinputhost.exe",
    "memory compression",
    "audiodg.exe",
    "spoolsv.exe",
    "msmpeng.exe",
    "securityhealthservice.exe",
    "wmiprvse.exe",
    "dllhost.exe",
    "backgroundtaskhost.exe",
    "applicationframehost.exe",
    "widgets.exe",
    "lockapp.exe",
}

LevelCallback = Callable[[float], None]


def is_proctap_available() -> bool:
    """Return True if proc-tap (proctap) is installed (zero-cost spec check)."""
    try:
        return importlib.util.find_spec("proctap") is not None
    except Exception:
        return False


def list_running_audio_processes() -> list[str]:
    """Return a clean, prioritized list of running user-app executables for per-process capture."""
    running_by_lower: dict[str, str] = {}
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").strip()
            if not name or not name.lower().endswith(".exe"):
                continue
            low = name.lower()
            if low in _IGNORED_SYSTEM_PROCS:
                continue
            running_by_lower.setdefault(low, name)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    ordered: list[str] = []
    seen: set[str] = set()

    # Always include Discord.exe first if running, plus other known media/browser apps
    for app in _PRIORITY_AUDIO_APPS:
        low = app.lower()
        if low in running_by_lower and low not in seen:
            ordered.append(running_by_lower[low])
            seen.add(low)

    # Append remaining running user executables alphabetically
    others = sorted(
        (name for low, name in running_by_lower.items() if low not in seen),
        key=str.lower,
    )
    ordered.extend(others)

    if "discord.exe" not in seen:
        ordered.insert(0, "Discord.exe")

    return ordered


def find_root_pid(process_name: str = "Discord.exe") -> Optional[int]:
    """Resolve the root PID of a multi-process app (e.g., Discord.exe) for tree capture."""
    target_lower = process_name.lower()
    matching: dict[int, tuple[int, float]] = {}

    for proc in psutil.process_iter(["pid", "ppid", "name", "create_time"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name == target_lower:
                pid = int(proc.info["pid"])
                ppid = int(proc.info.get("ppid") or 0)
                ctime = float(proc.info.get("create_time") or 0.0)
                matching[pid] = (ppid, ctime)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    if not matching:
        return None

    # A root process has a parent PID that is not itself another matching process
    roots = [
        (ctime, pid)
        for pid, (ppid, ctime) in matching.items()
        if ppid not in matching
    ]
    if roots:
        roots.sort()
        return roots[0][1]

    # Fallback: oldest matching process
    oldest = sorted((ctime, pid) for pid, (_, ctime) in matching.items())
    return oldest[0][1]


def cleanup_wav_file(wav_path: Optional[str]) -> None:
    """Safely delete a temporary WAV file if it exists."""
    if not wav_path:
        return
    try:
        if os.path.exists(wav_path):
            os.remove(wav_path)
    except OSError as exc:
        logger.debug("Could not delete temp wav %s: %s", wav_path, exc)


def _create_temp_wav_path() -> str:
    fd, path = tempfile.mkstemp(prefix="lyricslarper_", suffix=".wav")
    os.close(fd)
    return path


def downmix_int16_to_stereo(pcm_bytes: bytes, channels: int) -> tuple[bytes, int]:
    """Downmix multi-channel (>2ch surround headset) int16 PCM cleanly to 2ch stereo.

    Mono (1ch) and stereo (2ch) inputs are returned unchanged.
    For 6ch (5.1) / 8ch (7.1) surround layouts, blends front/center/surround channels
    smoothly into stereo without clipping.
    """
    ch = max(1, int(channels))
    if ch <= 2 or not pcm_bytes:
        return pcm_bytes, ch

    frame_bytes = ch * 2
    usable = len(pcm_bytes) - (len(pcm_bytes) % frame_bytes)
    if usable <= 0:
        return b"", 2

    samples = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32)
    frames = samples.reshape(-1, ch)

    if ch >= 6:
        # Standard Windows WASAPI surround order: FL, FR, FC, LFE, BL, BR [, SL, SR]
        fl = frames[:, 0]
        fr = frames[:, 1]
        fc = frames[:, 2] * 0.707
        bl = frames[:, 4] * 0.707
        br = frames[:, 5] * 0.707
        if ch >= 8:
            sl = frames[:, 6] * 0.707
            sr = frames[:, 7] * 0.707
            left = (fl + fc + bl + sl) / 2.2
            right = (fr + fc + br + sr) / 2.2
        else:
            left = (fl + fc + bl) / 1.85
            right = (fr + fc + br) / 1.85
    else:
        # Generic even/odd channel blend for 3ch/4ch/5ch devices
        left = np.mean(frames[:, 0::2], axis=1)
        right = np.mean(frames[:, 1::2], axis=1)

    stereo = np.stack((left, right), axis=1)
    clipped = np.clip(stereo, -32768.0, 32767.0).astype(np.int16)
    return clipped.tobytes(), 2


def normalize_pcm_int16(
    pcm_bytes: bytes,
    target_peak: float = 0.89,
    max_gain_db: float = 24.0,
) -> tuple[bytes, float, float, float]:
    """Remove DC offset and peak-normalize int16 PCM for optimal Shazam fingerprinting.

    Especially helpful for quiet Discord music bots (-20 to -30 dBFS).
    Returns ``(normalized_pcm_bytes, raw_rms, raw_peak, applied_gain_db)``.
    """
    if not pcm_bytes:
        return b"", 0.0, 0.0, 0.0

    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return b"", 0.0, 0.0, 0.0

    samples = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    # Remove DC offset so quiet normalization doesn't amplify static bias
    samples = samples - float(np.mean(samples))

    raw_rms = float(np.sqrt(np.mean(samples * samples)))
    raw_peak = float(np.max(np.abs(samples)))
    if raw_peak <= 1e-5:
        return pcm_bytes[:usable], raw_rms, raw_peak, 0.0

    max_linear_gain = float(10.0 ** (max_gain_db / 20.0))
    desired_gain = target_peak / raw_peak
    gain = min(max_linear_gain, max(1.0, desired_gain))
    gain_db = float(20.0 * np.log10(gain)) if gain > 1.0 else 0.0

    boosted = np.clip(samples * gain, -1.0, 1.0)
    out_bytes = (boosted * 32767.0).astype(np.int16).tobytes()
    return out_bytes, raw_rms, raw_peak, gain_db


def _compute_rms_int16(pcm_bytes: bytes) -> float:
    if not pcm_bytes:
        return 0.0
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return 0.0
    samples = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(samples * samples)))


def _rms_to_meter_level(rms: float) -> float:
    """Map linear RMS [0..1] to a visually responsive meter value [0..1]."""
    if rms <= 0.0005:
        return 0.0
    return float(min(1.0, (rms * 5.0) ** 0.6))


def _write_wav_int16(path: str, pcm_bytes: bytes, channels: int, sample_rate: int) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # 16-bit PCM
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)


class LiveAudioRecorder:
    """Continuous uninterrupted WASAPI / proc-tap recorder supporting zero-gap snapshots.

    Keeps the audio stream running while Stage 1 recognition queries Shazam so that
    if Stage 1 misses, Stage 2 can snapshot the full continuous ~11.5s buffer with
    zero splice gaps.
    """

    def __init__(
        self,
        source: AudioSourceMode = AudioSourceMode.SYSTEM,
        process_name: str = "Discord.exe",
        on_level: Optional[LevelCallback] = None,
    ) -> None:
        self._requested_source = source
        self._process_name = process_name or "Discord.exe"
        self._on_level = on_level

        self.capture_started_at: float = 0.0
        self.source_used: AudioSourceMode = AudioSourceMode.SYSTEM
        self.status_note: str = ""

        self._chunks: list[bytes] = []
        self._chunks_lock = threading.Lock()
        self._last_level_emit: float = 0.0
        self._is_float32: bool = False
        self._channels: int = 2
        self._sample_rate: int = 48000

        self._pyaudio = None
        self._stream = None
        self._proctap = None

    def __enter__(self) -> "LiveAudioRecorder":
        self.start()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.stop()

    def start(self) -> None:
        if self._requested_source in (AudioSourceMode.PROCESS, AudioSourceMode.DISCORD):
            if not is_proctap_available():
                self.status_note = "proc-tap unavailable — fell back to System Audio"
            else:
                root_pid = find_root_pid(self._process_name)
                if root_pid is None:
                    self.status_note = f"{self._process_name} not running — fell back to System Audio"
                else:
                    try:
                        self._start_proctap(root_pid)
                        return
                    except Exception as exc:
                        logger.warning(
                            "proc-tap start failed for %s (PID %d): %s; falling back to System Audio",
                            self._process_name,
                            root_pid,
                            exc,
                        )
                        self.status_note = f"{self._process_name} capture failed — fell back to System Audio"

        self._start_wasapi_loopback()

    def _start_proctap(self, pid: int) -> None:
        from proctap import ProcessAudioCapture, STANDARD_CHANNELS, STANDARD_SAMPLE_RATE

        self._is_float32 = True
        self._channels = int(STANDARD_CHANNELS)
        self._sample_rate = int(STANDARD_SAMPLE_RATE)
        self.source_used = AudioSourceMode.PROCESS
        self.status_note = f"Captured {self._process_name} (PID {pid})"

        def _on_data(pcm_bytes: bytes, _num_frames: int) -> None:
            if not pcm_bytes:
                return
            with self._chunks_lock:
                self._chunks.append(pcm_bytes)
            if self._on_level is not None:
                now = time.monotonic()
                if now - self._last_level_emit >= 0.06:
                    self._last_level_emit = now
                    try:
                        usable = len(pcm_bytes) - (len(pcm_bytes) % 4)
                        if usable > 0:
                            arr = np.frombuffer(pcm_bytes[:usable], dtype=np.float32)
                            self._on_level(_rms_to_meter_level(float(np.sqrt(np.mean(arr * arr)))))
                    except Exception:
                        pass

        tap = ProcessAudioCapture(pid=pid, on_data=_on_data)
        self.capture_started_at = time.monotonic()
        tap.start()
        self._proctap = tap

    def _start_wasapi_loopback(self) -> None:
        import pyaudiowpatch as pyaudio

        self._is_float32 = False
        self.source_used = AudioSourceMode.SYSTEM
        p = pyaudio.PyAudio()
        try:
            loopback = p.get_default_wasapi_loopback()
            self._channels = max(1, int(loopback["maxInputChannels"]))
            self._sample_rate = int(round(float(loopback["defaultSampleRate"])))

            def _callback(in_data, _frame_count, _time_info, _status):
                if in_data:
                    with self._chunks_lock:
                        self._chunks.append(in_data)
                    if self._on_level is not None:
                        now = time.monotonic()
                        if now - self._last_level_emit >= 0.06:
                            self._last_level_emit = now
                            try:
                                self._on_level(_rms_to_meter_level(_compute_rms_int16(in_data)))
                            except Exception:
                                pass
                return (None, pyaudio.paContinue)

            self.capture_started_at = time.monotonic()
            stream = p.open(
                format=pyaudio.paInt16,
                channels=self._channels,
                rate=self._sample_rate,
                frames_per_buffer=1024,
                input=True,
                input_device_index=int(loopback["index"]),
                stream_callback=_callback,
            )
            stream.start_stream()
            self._pyaudio = p
            self._stream = stream
        except Exception:
            try:
                p.terminate()
            except Exception:
                pass
            raise

    def wait_until_elapsed(
        self,
        target_sec: float,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Sleep until ``target_sec`` seconds have elapsed since start; returns False if cancelled."""
        deadline = self.capture_started_at + float(target_sec)
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            time.sleep(min(0.04, max(0.0, remaining)))
        return not (cancel_event is not None and cancel_event.is_set())

    def snapshot_wav(
        self,
        silence_threshold: float = DEFAULT_SILENCE_RMS_THRESHOLD,
    ) -> CaptureResult:
        """Write all continuous audio captured so far into a normalized temp WAV file."""
        with self._chunks_lock:
            raw_bytes = b"".join(self._chunks)
        elapsed = time.monotonic() - self.capture_started_at

        if self._is_float32:
            usable = len(raw_bytes) - (len(raw_bytes) % 4)
            if usable > 0:
                flt = np.nan_to_num(
                    np.frombuffer(raw_bytes[:usable], dtype=np.float32),
                    nan=0.0,
                    posinf=1.0,
                    neginf=-1.0,
                )
                int16_bytes = (np.clip(flt, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
            else:
                int16_bytes = b""
            out_channels = self._channels
        else:
            int16_bytes, out_channels = downmix_int16_to_stereo(raw_bytes, self._channels)

        norm_pcm, rms, raw_peak, gain_db = normalize_pcm_int16(int16_bytes)
        is_silent = (not int16_bytes) or (rms < silence_threshold)
        audio_sec = (
            len(norm_pcm) / (2.0 * out_channels * self._sample_rate)
            if self._sample_rate > 0 and out_channels > 0
            else 0.0
        )

        wav_path = _create_temp_wav_path()
        try:
            _write_wav_int16(wav_path, norm_pcm, channels=out_channels, sample_rate=self._sample_rate)
        except Exception:
            cleanup_wav_file(wav_path)
            raise

        src_desc = self._process_name if self.source_used == AudioSourceMode.PROCESS else "System Audio"
        logger.info(
            "Captured %s (continuous): %.2fs (wall %.2fs) @ %dHz/%dch | rms=%.4f peak=%.4f gain=+%.1fdB",
            src_desc,
            audio_sec,
            elapsed,
            self._sample_rate,
            out_channels,
            rms,
            raw_peak,
            gain_db,
        )

        return CaptureResult(
            wav_path=wav_path,
            capture_started_at=self.capture_started_at,
            duration_sec=elapsed,
            rms=rms,
            is_silent=is_silent,
            source_used=self.source_used,
            status_note=self.status_note,
        )

    def stop(self) -> None:
        if self._proctap is not None:
            try:
                self._proctap.stop()
            except Exception as exc:
                logger.debug("Error stopping proc-tap: %s", exc)
            finally:
                self._proctap = None

        if self._stream is not None:
            try:
                self._stream.stop_stream()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

        if self._pyaudio is not None:
            try:
                self._pyaudio.terminate()
            except Exception:
                pass
            self._pyaudio = None
