# LyricsLarper — Project Rules

## Goal
Lightweight Windows 10/11 background desktop app with a modern PySide6 UI that identifies live desktop audio (or a single target process tree like `Discord.exe`) on a global hotkey (`Ctrl+Alt+S`) and displays real-time synced karaoke-style lyrics.

## Architecture & Stack Constraints
- **Platform:** Windows 10 (20H1+) / Windows 11, Python 3.11–3.14 inside `.venv`.
- **UI Framework:** `PySide6` (Qt 6 Widgets + QSS styling). Use Qt's native `QSystemTrayIcon` (do NOT use `pystray`). Build a frameless, rounded, dark translucent window (`Qt.FramelessWindowHint` + `Qt.WA_TranslucentBackground`), draggable title area, Always-on-Top toggle, and a compact 2-line gaming Overlay Mode with an optional click-through toggle.
- **Desktop Audio Loopback:** `PyAudioWPatch` (WASAPI loopback, no virtual audio cables, no microphone). Query `get_default_wasapi_loopback()` fresh on each capture so switching headsets works without restarting.
- **Per-Process Capture (Optional):** `proc-tap` + `psutil`, resolving the root PID for multi-process apps like `Discord.exe` so the full process tree is captured. Degrade gracefully to System Audio mode if `proc-tap` is unavailable.
- **Song Recognition & Sync Offset:** `shazamio` (free, no API key, no FFmpeg). Record `capture_started_at = time.monotonic()` immediately before recording starts, and extract `matches[0]["offset"]` (seconds), cover art URL (`track["images"]["coverart"]`), title, artist, album, and share URL.
- **Synced Lyrics:**
  1. Primary: Query `https://lrclib.net/api/get` (with `/api/search` fallback) via `httpx` using a custom header (`User-Agent: LyricsLarper/1.0`). Parse LRC `[mm:ss.xx]` timestamps into sorted `(time_sec, text)` tuples, falling back to `plainLyrics` if unsynced.
  2. Secondary fallback: `syncedlyrics` if LRCLIB returns no match.
- **Real-Time Sync Clock:** Drive active lyric highlighting with a `QTimer` (30–60ms interval) using `current_time = match_offset + (time.monotonic() - capture_started_at) + user_nudge_sec`. Include `-0.5s` / `+0.5s` sync nudge controls.
- **Notifications:** `windows-toasts` (`InteractableWindowsToaster`) + `pyperclip` for silent native notifications when minimized, with **Copy Track**, **Open Link**, and **Open Lyrics** buttons.
- **Global Hotkey:** `pynput` (`<ctrl>+<alt>+s`) bridged safely to the UI thread via Qt `Signal`.
- **Background Entrypoint:** `.pyw` launcher so `pythonw.exe` runs with no console window.

## Engineering Guardrails
- Keep audio capture, Shazam recognition, and lyrics HTTP requests off the Qt main thread (`QThread` / worker signals) and guard overlapping hotkey presses with a non-blocking lock.
- Always delete temporary `.wav` files in a `finally` block.
- Maintain `pythonw.exe` compatibility (never assume `sys.stdout` or `sys.stderr` exist).
- Modular package structure under `src/lyricslarper/`: `audio.py`, `recognizer.py`, `lyrics.py`, `notifier.py`, `ui/main_window.py`, `ui/lyrics_widget.py`, `ui/styles.qss`.