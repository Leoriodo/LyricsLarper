"""Offline demo track, cover art generator, and timed lyrics for --demo preview mode."""

from __future__ import annotations

import io
import math

from PIL import Image, ImageDraw

from .lyrics import parse_lrc
from .models import LyricsResult, TrackInfo

DEMO_LRC = """
[ti:Midnight Neon Drive (Demo)]
[ar:LyricsLarper Synthwave]
[al:Live Sync Preview]
[00:00.50]Welcome to LyricsLarper — live synced lyrics preview
[00:04.20]Streetlights blur across the windshield glass tonight
[00:08.10]Sub-bass humming through the quiet midnight air
[00:12.00]Every lyric centers smoothly right on time
[00:15.80]Click any line below to jump and re-sync the clock
[00:19.60]Use -0.5s or +0.5s to fine-tune the offset live
[00:23.50]Pin the window on top or switch to 2-line Overlay Mode
[00:27.40]Ambient colors shift to match the album cover art
[00:31.20]♪
[00:34.00]Neon horizons glowing softly in the rain
[00:37.90]Zero virtual cables — pure Windows WASAPI loopback
[00:41.80]Switch to Discord.exe to isolate your voice channel bot
[00:45.70]Press Ctrl+Alt+S anytime to spot what's playing live
[00:49.60]Minimize to the tray for silent native toast alerts
[00:53.50]Copy the track or jump straight to the lyrics in one click
[00:57.40]Chasing midnight frequencies until the morning light
[01:01.30]Demo loop complete — press Identify or click any line to replay
""".strip()


def build_demo_track() -> tuple[TrackInfo, LyricsResult, bytes]:
    """Return a realistic mock TrackInfo, synced LyricsResult, and PNG cover-art bytes."""
    track = TrackInfo(
        title="Midnight Neon Drive (Demo)",
        artist="LyricsLarper Synthwave",
        album="Live Sync Preview",
        cover_art_url="",
        share_url="https://lrclib.net/",
        match_offset=0.0,
        duration_sec=66.0,
    )
    lyrics = LyricsResult(
        synced_lines=parse_lrc(DEMO_LRC),
        plain_lyrics="\n".join(line.text for line in parse_lrc(DEMO_LRC) if line.text),
        source="demo",
    )
    cover_bytes = _generate_demo_cover_png(size=256)
    return track, lyrics, cover_bytes


def _generate_demo_cover_png(size: int = 256) -> bytes:
    """Generate a vibrant synthwave-inspired album cover PNG for offline --demo mode."""
    img = Image.new("RGB", (size, size), (14, 18, 42))
    px = img.load()
    for y in range(size):
        ny = y / max(1, size - 1)
        for x in range(size):
            nx = x / max(1, size - 1)
            # Diagonal indigo -> violet -> magenta -> cyan glow
            r = int(28 + 145 * (ny ** 1.2) + 55 * nx * (1.0 - ny))
            g = int(22 + 55 * (1.0 - ny) + 95 * (nx ** 1.6))
            b = int(78 + 135 * (1.0 - 0.35 * ny) + 30 * math.sin(nx * math.pi))
            px[x, y] = (min(255, r), min(255, g), min(255, b))

    draw = ImageDraw.Draw(img, "RGBA")
    # Glowing sun circle
    cx, cy, rad = size // 2, int(size * 0.44), int(size * 0.24)
    draw.ellipse(
        (cx - rad - 12, cy - rad - 12, cx + rad + 12, cy + rad + 12),
        fill=(244, 114, 182, 55),
    )
    draw.ellipse(
        (cx - rad, cy - rad, cx + rad, cy + rad),
        fill=(251, 146, 60, 225),
    )
    # Retro horizontal horizon stripes
    horizon_y = int(size * 0.60)
    draw.rectangle((0, horizon_y, size, size), fill=(15, 16, 40, 215))
    for i in range(6):
        y = horizon_y + int((i + 1) ** 1.55 * 6)
        if y < size:
            draw.line((0, y, size, y), fill=(56, 189, 248, 175), width=2)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
