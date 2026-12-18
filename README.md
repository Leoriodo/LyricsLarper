# LyricsLarper

Lightweight Windows 10/11 background desktop app with a modern PySide6 glassmorphic UI that identifies live desktop audio (or any specific running app like `Discord.exe`, `chrome.exe`, or `Spotify.exe`) on a global hotkey (`Ctrl+Alt+S`) and displays real-time synced karaoke-style lyrics.

## Features

- **Zero-cable desktop audio capture:** Uses Windows WASAPI loopback via `PyAudioWPatch` (re-queried fresh on every capture so switching headsets works without restarting) with automatic 5.1/7.1 surround-headset stereo downmixing and a live audio input level meter + cancel button.
- **Any-app per-process capture:** Uses `proc-tap` + `psutil` to isolate any running app's full process tree (`Discord.exe`, `chrome.exe`, `msedge.exe`, `Spotify.exe`, etc.), gracefully falling back to System Audio if unavailable.
- **100% Free Multi-Stage Song Recognition + Sync Anchor:** Uses `shazamio` as the zero-config primary engine, with a built-in **free offline Vocal-to-Lyrics AI fallback** (`faster-whisper` + public Genius lyric search + LRCLIB timestamp alignment — zero accounts, zero API keys) for Opus-compressed Discord voice bots (like Jockie Music), plus manual **Search Song & Lyrics** (`•••`) with 1-click line sync.
- **Synced karaoke lyrics & version picker:** Queries [LRCLIB](https://lrclib.net/) (with automatic Shazam title/remaster/feat cleanup) + `syncedlyrics` fallback, smooth centered auto-scrolling, click-any-line to re-sync, **Play/Pause (`Space`)**, `-0.5s` / `+0.5s` nudges, **Copy Lyrics**, **Switch Lyrics** candidate search, and plain-lyrics fallback.
- **Windows Media Sync (SMTC) & Auto-Spot Mode:** Automatically pauses, resumes, and tracks seeks (forward/rewind) when your media player changes state, plus optional **Auto-Spot Mode** to identify the next track automatically.
- **Built-in 1-Click Updates:** Click **Check for Updates** in **⚙ Settings** (or the system tray menu) to check GitHub Releases and install updates in-place without losing your settings, themes, history, or downloaded AI models.
- **Modern frameless UI, Windows Snap & Gaming Overlay Mode:** Dark translucent rounded window with dynamic ambient gradient tinted from cover art, native Windows 10/11 Snap (drag-to-edge/corner, `Win + Arrow`, Snap Layouts, and 8-edge resizing), Always-on-Top pin, compact 2-line Overlay Mode, and toggleable Click-Through (`Ctrl+Alt+T`).
- **Song History & Custom Themes:** Persistent song history log with search/Spotify/YouTube/Lyrics actions, plus 6 built-in themes, custom accent color picker, opacity slider, and lyric font sizing.
- **Native Windows polish:** Single-instance guard (second launch focuses the existing window), remembered Full/Overlay window geometry (safe across unplugged monitors), silent Windows Toasts with album art thumbnails, rotating logs, one-click Startup toggle, and Start Menu / Desktop shortcut installer.

---

## Requirements

- Windows 10 (20H1 / build 19041+) or Windows 11
- Python 3.11–3.14

---

## Setup

### Easiest (One-Click Installer)
1. Download the latest ZIP from [Releases](https://github.com/Leoriodo/LyricsLarper/releases/latest) (or click **Code → Download ZIP**) and extract it anywhere (e.g. `Documents\LyricsLarper`).
2. Double-click **`Setup.bat`**. It automatically detects (or offers to install) Python 3.11–3.14, creates `.venv`, installs dependencies, creates Start Menu & Desktop shortcuts with the LyricsLarper icon, and offers to launch the app.

### Manual Setup (or Git Clone)
```powershell
git clone https://github.com/Leoriodo/LyricsLarper.git
cd LyricsLarper

# 1. Create virtual environment (Python 3.11-3.14)
py -3.13 -m venv .venv

# 2. Install dependencies
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

---

## Running LyricsLarper

### Background mode (no console window)
```powershell
.\.venv\Scripts\pythonw.exe lyricslarper.pyw
```

### Demo mode (preview UI, themes, history & synced lyrics without live audio)
```powershell
.\.venv\Scripts\python.exe lyricslarper.pyw --demo
```

### Install Windows Start Menu / Desktop Shortcuts & Login Auto-Start
You can install shortcuts and toggle Windows Startup directly from **⚙ Settings** inside the app, or run:
```powershell
.\.venv\Scripts\python.exe install_shortcut.py --startup
```

### Optional CLI flags
| Flag | Default | Description |
| :--- | :--- | :--- |
| `--demo` | off | Loads a mock track with cover art and timed lyrics immediately |
| `--hotkey "<combo>"` | saved / `<ctrl>+<alt>+s` | Override global identify hotkey in `pynput` format |
| `--clickthrough-hotkey "<combo>"` | saved / `<ctrl>+<alt>+t` | Override global Click-Through toggle hotkey |
| `--duration <sec>` | saved / `8.0` | Override audio capture window in seconds (`4.0–12.0`) |
| `--minimized` | off | Start silently in the system tray |
| `--allow-multiple` | off | Bypass the single-instance check |

---

## Gaming Overlay & Click-Through Mode

1. Click **Overlay** in the title bar (or use the system tray menu) to collapse into a compact 2-line karaoke HUD (its screen position is remembered separately from Full Mode).
2. Enable **Pin** (Always-on-Top) to keep it visible above borderless-windowed games.
3. Toggle **Click-Through** (ghost mode) via the button, system tray menu, or **`Ctrl+Alt+T`** so mouse clicks pass right through the overlay to your game.
4. To disable Click-Through anytime:
   - Press **`Ctrl+Alt+T`** (customizable in Settings), **or**
   - Left-click the **LyricsLarper** icon in the Windows system tray, **or**
   - Right-click the tray icon and uncheck **Click-Through (Ghost Mode)**, **or**
   - Click **Open Lyrics** on a track notification toast.

---

## Discord Voice Bots & Free Offline Vocal AI Fallback

Discord voice channels re-encode music bots (such as Jockie Music) through Opus + WebRTC jitter buffering, which often breaks Shazam's spectral fingerprint matcher. LyricsLarper solves this with two **100% free, zero-account, zero-API-key** mechanisms:

1. **Automatic Local Vocal-to-Lyrics AI Fallback (Enabled by Default):**
   - When Shazam returns no match, LyricsLarper isolates the center vocal channel, transcribes the sung lyrics locally on CPU using **`faster-whisper`** (`small` model by default, one-time ~480 MB download with live progress bar saved to `%LOCALAPPDATA%\LyricsLarper\models`), searches Genius's public lyric index, and aligns the transcribed lines against LRCLIB timestamps to **auto-sync the live karaoke clock**.
   - Works in English, Spanish, and 90+ languages. You can switch between `tiny` / `base` / `small` models or toggle it in **⚙ Settings**.
2. **Instant Manual Search & 1-Click Sync:**
   - Open the **`•••`** menu (or click **Search Song** if an instrumental clip isn't matched), type the track title from the Discord bot's embed to load synced lyrics + cover art, and click the line currently being sung to lock sync immediately.

---

## Data & Logs Location

All user files are stored under `%LOCALAPPDATA%\LyricsLarper\`:
- `settings.json` — Hotkeys, window geometry, audio source, capture duration, Auto-Spot & SMTC toggles
- `theme.json` — Theme preset, accent color, opacity, cover tint toggle, lyric font size
- `history.json` — Song identification history log (up to 200 recent tracks)
- `logs\lyricslarper.log` — Rotating application log (1 MB × 2 backups)

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -v
```
