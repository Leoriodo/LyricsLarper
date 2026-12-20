<p align="center">
  <img src="src/lyricslarper/ui/assets/icon_idle.png" alt="LyricsLarper Icon" width="128" height="128" />
</p>

<h1 align="center">LyricsLarper</h1>

<p align="center">
  <strong>Lightweight Windows 10/11 desktop app that identifies live desktop or Discord audio on a global hotkey (<code>Ctrl+Alt+S</code>) and displays real-time synced karaoke lyrics.</strong>
</p>

<p align="center">
  100% Free &bull; No API Keys &bull; No Accounts &bull; No Virtual Audio Cables
</p>

---

## Quick Start (Recommended)

### Option 1 — Standalone Windows App (No Python Needed)
1. Go to [Releases](https://github.com/Leoriodo/LyricsLarper/releases/latest) and download **`LyricsLarper-Windows-x64.zip`**.
2. Extract it anywhere and double-click **`LyricsLarper.exe`**.

### Option 2 — Lightweight Source Install (3 Steps, Supports 1-Click In-App Updates)
1. **Download:** Click the green **`<> Code`** button above → **`Download ZIP`** (or `Source code (zip)` from [Releases](https://github.com/Leoriodo/LyricsLarper/releases/latest)).
2. **Extract:** Unzip the folder somewhere permanent on your PC (for example, `Documents\LyricsLarper`).
3. **Install & Run:** Double-click **`Setup.bat`** inside the folder.
   - Automatically finds (or offers to install) Python 3.11–3.14.
   - Sets up an isolated `.venv` and installs all required packages (takes ~1–2 minutes on the first run).
   - Creates **Start Menu** and **Desktop** shortcuts with the LyricsLarper icon and asks if you want to launch it right away.

> **After setup:** Launch **LyricsLarper** anytime from your **Desktop** or **Start Menu**, and optionally turn on **Launch at Windows startup** inside **⚙ Settings**.

---

## Everyday Controls

| Action | How |
| :--- | :--- |
| **Identify playing song** | Press **`Ctrl+Alt+S`** anywhere (or click **Spot**) |
| **Pause / Resume lyrics** | Press **`Space`** (or click the Play/Pause button) |
| **Fine-tune lyric timing** | Click **`-0.5s` / `+0.5s`** (also appears on hover in Overlay Mode), or click any lyric line to jump straight to it |
| **Compact Gaming Overlay** | Click the **Overlay** icon in the title bar |
| **Click-Through (Ghost Mode)** | Press **`Ctrl+Alt+T`** (or click the Ghost icon / tray icon to turn off) |
| **Switch Audio Source** | Click **System ▾** in the top bar to capture **System Audio** or isolate a specific app like `Discord.exe` or `Spotify.exe` |
| **Check for Updates** | Open **⚙ Settings → Check for Updates** (or right-click the system tray icon) for 1-click in-app updates |

---

## Features

- **Zero-cable desktop audio capture:** Captures Windows WASAPI loopback via `PyAudioWPatch` (re-queried fresh on every capture so switching headsets works without restarting) with automatic 5.1/7.1 surround downmixing and a live audio level meter.
- **Per-app audio isolation:** Optionally capture only a specific app's process tree (`Discord.exe`, `chrome.exe`, `Spotify.exe`, etc.) via `proc-tap` + `psutil`, gracefully falling back to System Audio if unavailable.
- **100% Free Multi-Stage Song Recognition:** Uses `shazamio` as the fast primary engine, plus a built-in **free offline Vocal-to-Lyrics AI fallback** (`faster-whisper` + public Genius search + LRCLIB timestamp alignment) for Opus-compressed Discord music bots (like Jockie Music), and manual **Search Song & Lyrics** (`•••`).
- **Synced karaoke lyrics & version picker:** Queries [LRCLIB](https://lrclib.net/) + `syncedlyrics` fallback with smooth centered auto-scroll, click-any-line sync, **Copy Lyrics**, **Switch Lyrics**, and plain-lyrics fallback.
- **Windows Media Sync (SMTC) & Auto-Spot Mode:** Automatically pauses, resumes, and tracks seeks (forward/rewind) when your media player changes state, plus optional **Auto-Spot Mode** to identify the next track automatically.
- **Frameless Glass UI, Windows Snap & Gaming Overlay:** Dynamic ambient gradient tinted from cover art, native Windows 10/11 Snap & edge resizing, Always-on-Top pin, compact auto-wrapping 2-line Overlay Mode, and toggleable Click-Through (`Ctrl+Alt+T`).
- **Song History, Custom Themes & 1-Click Updates:** Persistent song history with Spotify/YouTube links, 6 built-in themes + custom accent/opacity/font sizing, silent Windows Toasts, and built-in GitHub Release updates.

---

## Discord Voice Bots & Free Offline Vocal AI Fallback

Discord voice channels compress music bots (such as Jockie Music) with Opus + WebRTC jitter buffering, which can break Shazam's audio fingerprint. LyricsLarper handles this automatically with **zero accounts and zero API keys**:

1. **Automatic Local Vocal AI Fallback (Enabled by Default):**
   - If Shazam misses, LyricsLarper isolates vocals, transcribes the sung lyrics locally on CPU using **`faster-whisper`** (`small` model by default, one-time ~480 MB download with live progress bar stored in `%LOCALAPPDATA%\LyricsLarper\models`), searches Genius, and aligns the lyrics against LRCLIB timestamps to **auto-sync the karaoke clock**.
   - Supports English, Spanish, and 90+ languages. Switch between `tiny` / `base` / `small` models or toggle it anytime in **⚙ Settings**.
2. **Manual Search & 1-Click Sync:**
   - Click **`•••` → Search Song / Switch Lyrics** (or **Search Song** on any miss screen), pick the track, and click the line currently being sung to lock sync immediately.

---

## Manual / Developer Setup

**Requirements:** Windows 10 (20H1 / build 19041+) or Windows 11, Python 3.11–3.14.

```powershell
git clone https://github.com/Leoriodo/LyricsLarper.git
cd LyricsLarper

# Create virtual environment and install dependencies
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Run in background mode (no console window)
.\.venv\Scripts\pythonw.exe lyricslarper.pyw

# Or preview the UI with mock synced lyrics (no audio needed)
.\.venv\Scripts\python.exe lyricslarper.pyw --demo

# Optional: Install Start Menu/Desktop shortcuts + Windows login startup
.\.venv\Scripts\python.exe install_shortcut.py --startup
```

### Optional CLI Flags
| Flag | Default | Description |
| :--- | :--- | :--- |
| `--demo` | off | Preview UI, themes & synced lyrics with a built-in demo track |
| `--hotkey "<combo>"` | saved / `<ctrl>+<alt>+s` | Override global identify hotkey (`pynput` format) |
| `--clickthrough-hotkey "<combo>"` | saved / `<ctrl>+<alt>+t` | Override global Click-Through toggle hotkey |
| `--duration <sec>` | saved / `8.0` | Override audio capture window in seconds (`4.0–12.0`) |
| `--minimized` | off | Start silently in the system tray |
| `--allow-multiple` | off | Bypass the single-instance guard |

### Running Tests
```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -v
```

### User Data & Logs
Stored locally in `%LOCALAPPDATA%\LyricsLarper\` (`settings.json`, `theme.json`, `history.json`, `models\`, and `logs\lyricslarper.log`).
