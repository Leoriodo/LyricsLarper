"""Main frameless glassmorphic PySide6 window, Overlay Mode, tray icon, and worker thread."""

from __future__ import annotations

import ctypes
import io
import logging
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from typing import Optional

import httpx
import pyperclip
from PIL import Image
from PySide6.QtCore import (
    QEvent,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QCloseEvent,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSlider,
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollBar,
    QSizeGrip,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .. import (
    APP_NAME,
    APP_USER_AGENT,
    DEFAULT_CAPTURE_SECONDS,
    DEFAULT_CLICKTHROUGH_HOTKEY,
    DEFAULT_HOTKEY,
)
from ..audio import (
    LiveAudioRecorder,
    cleanup_wav_file,
    is_proctap_available,
    list_running_audio_processes,
)
from ..demo import build_demo_track
from ..game_profiles import GameOverlayWatcher, derive_app_display_name, match_game_profile
from ..history import HistoryEntry, HistoryStore
from ..hotkey import GlobalHotkeyBridge
from ..lyrics import (
    LyricsCandidate,
    LyricsFetcher,
    build_music_search_urls,
    is_instrumental_title,
    strip_instrumental_marker,
)
from ..media_sync import (
    SmtcSessionInfo,
    WindowsMediaObserver,
    is_same_smtc_track,
    parse_smtc_metadata,
    read_smtc_thumbnail_bytes,
    smtc_artist_matches_track,
    smtc_matches_track,
)
from ..models import (
    AudioSourceMode,
    LyricsResult,
    TrackInfo,
    compute_nudge_for_target_time,
    compute_playback_time,
    format_timestamp,
)
from ..notifier import SongNotifier
from ..nudge_store import NudgeStore
from ..recognizer import (
    RecognitionConfig,
    ShazamRateLimitError,
    fetch_cover_art_url,
    is_shazam_rate_limited,
    recognize_wav,
    recognize_with_fallback,
    shazam_retry_wait_remaining,
    should_skip_early_shazam_probe,
)
from ..romanizer import precompute_romanization, unload_romanizer_caches
from ..settings import AppSettings, GameOverlayProfile, SettingsStore, clamp_rect_to_screens
from ..shortcuts import generate_app_icon, get_launcher_paths, render_app_icon_image
from ..theme import (
    ThemeConfig,
    ThemeStore,
    build_dynamic_theme_qss,
    compute_ui_scale,
    hex_to_rgb,
    normalize_font_family,
    normalize_hex_color,
    normalize_optional_hex_color,
)
from ..translator import precompute_translation, translate_lines
from .history_panel import HistoryPanel
from .icons import IconButton, render_vector_icon
from .lyrics_picker_panel import LyricsPickerPanel
from .lyrics_widget import (
    LyricLineLabel,
    LyricsWidget,
    compute_karaoke_colors,
    draw_karaoke_wrapped_text,
)
from .settings_panel import SettingsPanel
from .theme_panel import ThemePanel
from .toast_banner import ToastBanner, is_windows_dnd_active
from .win32_window import (
    DEFAULT_RESIZE_BORDER_DIP,
    HTCAPTION,
    HTCLIENT,
    HTMAXBUTTON,
    HTTRANSPARENT,
    IDC_ARROW,
    IDC_HAND,
    IDC_IBEAM,
    WM_EXITSIZEMOVE,
    WM_GETMINMAXINFO,
    WM_MOUSELEAVE,
    WM_NCCALCSIZE,
    WM_NCHITTEST,
    WM_NCLBUTTONDOWN,
    WM_NCLBUTTONUP,
    WM_NCMOUSELEAVE,
    WM_NCMOUSEMOVE,
    WM_SETCURSOR,
    apply_frameless_snap_style,
    apply_window_ico,
    compute_resize_hittest,
    destroy_hicons,
    extract_signed_lparam_xy,
    get_maximized_frame_padding_px,
    get_window_rect,
    handle_get_minmax_info,
    set_click_through_style,
    set_topmost_style,
    set_win32_cursor,
    show_window_maximize_toggle,
    track_nc_mouse_leave,
)

logger = logging.getLogger(__name__)

# Default ambient gradient colors (deep slate-blue & indigo)
DEFAULT_AMBIENT_PRIMARY = QColor(24, 58, 96)
DEFAULT_AMBIENT_SECONDARY = QColor(36, 26, 72)


def extract_ambient_colors(image_bytes: bytes) -> tuple[QColor, QColor]:
    """Extract two moody, readable ambient gradient colors from cover art bytes."""
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        small = img.resize((32, 32), Image.Resampling.BILINEAR)
        pixels = list(small.getdata())
        if not pixels:
            return DEFAULT_AMBIENT_PRIMARY, DEFAULT_AMBIENT_SECONDARY

        # Split upper and lower halves and boost/clamp luminance for dark-UI readability
        mid = len(pixels) // 2
        top_avg = _average_vibrant_rgb(pixels[:mid])
        bot_avg = _average_vibrant_rgb(pixels[mid:])
        return _tone_for_ambient(*top_avg), _tone_for_ambient(*bot_avg)
    except Exception as exc:
        logger.debug("Cover art color extraction failed: %s", exc)
        return DEFAULT_AMBIENT_PRIMARY, DEFAULT_AMBIENT_SECONDARY


def _average_vibrant_rgb(pixels: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    total_r = total_g = total_b = total_w = 0.0
    for r, g, b in pixels:
        mx = max(r, g, b)
        mn = min(r, g, b)
        sat = (mx - mn) / 255.0
        # Weight vibrant pixels higher so gray borders don't wash out the accent
        weight = 0.25 + (sat * sat * 2.5)
        total_r += r * weight
        total_g += g * weight
        total_b += b * weight
        total_w += weight
    if total_w <= 0:
        return (28, 56, 92)
    return (int(total_r / total_w), int(total_g / total_w), int(total_b / total_w))


def _tone_for_ambient(r: int, g: int, b: int) -> QColor:
    color = QColor(r, g, b)
    h, s, v, _ = color.getHsvF()
    if h < 0:
        h = 0.58
    # Keep saturation vivid enough to feel alive, but value subdued so white text pops
    s = min(0.82, max(0.32, s * 1.15))
    v = min(0.42, max(0.18, v * 0.65))
    toned = QColor()
    toned.setHsvF(h, s, v, 1.0)
    return toned


def create_rounded_pixmap(image_bytes: bytes, size: int = 64, radius: int = 12) -> Optional[QPixmap]:
    """Decode cover-art bytes into a crisp rounded-corner QPixmap."""
    pix = QPixmap()
    if not pix.loadFromData(image_bytes):
        return None

    scaled = pix.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    # Center-crop to exact square
    x_off = max(0, (scaled.width() - size) // 2)
    y_off = max(0, (scaled.height() - size) // 2)
    cropped = scaled.copy(x_off, y_off, size, size)

    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, cropped)
    painter.end()
    return out


_TRAY_ICON_CACHE: dict[bool, QIcon] = {}
_BADGE_PIXMAP_CACHE: dict[tuple[int, bool, int], QPixmap] = {}


def render_app_badge_pixmap(size: int, listening: bool = False, radius: int = 0) -> QPixmap:
    """Return a crisp cached QPixmap of the LyricsLarper icon (optionally rounded)."""
    key = (int(size), bool(listening), int(radius))
    cached = _BADGE_PIXMAP_CACHE.get(key)
    if cached is not None and not cached.isNull():
        return cached
    icon = create_tray_icon(listening=listening)
    pix = icon.pixmap(size, size)
    if radius > 0 and not pix.isNull():
        out = QPixmap(size, size)
        out.fill(Qt.GlobalColor.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
        painter.setClipPath(path)
        painter.drawPixmap(0, 0, pix)
        painter.end()
        pix = out
    _BADGE_PIXMAP_CACHE[key] = pix
    return pix


def create_tray_icon(listening: bool = False) -> QIcon:
    """Build (and cache) a crisp multi-resolution LyricsLarper icon (violet idle / amber listening)."""
    cached = _TRAY_ICON_CACHE.get(listening)
    if cached is not None and not cached.isNull():
        return cached
    icon = QIcon()
    base_img = render_app_icon_image(size=256, listening=listening)
    for size in (16, 24, 32, 48, 64, 128, 256):
        scaled = base_img if size == 256 else base_img.resize((size, size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        scaled.save(buf, format="PNG")
        pix = QPixmap()
        if pix.loadFromData(buf.getvalue(), "PNG"):
            icon.addPixmap(pix)
    _TRAY_ICON_CACHE[listening] = icon
    return icon


class OverlayLyricsCanvas(QWidget):
    """Pure QPainter 2-line lyrics display for Compact Overlay Mode.

    Draws directly with QPainter instead of calling QLabel.setStyleSheet/setText inside a
    fixed-size WS_EX_LAYERED window, completely eliminating Windows DWM repaint stalls and
    word-wrap layout glitches during live lyric transitions.
    """

    def __init__(self, initial_text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._current_text: str = initial_text
        self._next_text: str = ""
        self._base_font_size: int = 19
        self._font_family: str = ""
        self._text_color_hex: str = "#FFFFFF"
        self._accent_hex: str = "#38BDF8"
        self._karaoke_color_hex: str = ""
        self._transparent_mode: bool = False
        self._karaoke_sweep: bool = True
        self._karaoke_progress: float = 0.0
        self._layout_cache_key: Optional[tuple] = None
        self._layout_cache_val: Optional[tuple] = None
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def lines(self) -> tuple[str, str]:
        return (self._current_text, self._next_text)

    def set_base_font_size(self, lyric_font_size: int) -> None:
        size = max(15, min(26, int(lyric_font_size)))
        if size != self._base_font_size:
            self._base_font_size = size
            self._layout_cache_key = None
            self.update()

    def set_font_family(self, font_family: str) -> None:
        cleaned = normalize_font_family(font_family)
        if cleaned != self._font_family:
            self._font_family = cleaned
            self._layout_cache_key = None
            self.update()

    def set_text_color(self, hex_color: str) -> None:
        cleaned = normalize_hex_color(hex_color, "#FFFFFF")
        if cleaned != self._text_color_hex:
            self._text_color_hex = cleaned
            self.update()

    def set_accent_color(self, hex_color: str) -> None:
        cleaned = normalize_hex_color(hex_color, "#38BDF8")
        if cleaned != self._accent_hex:
            self._accent_hex = cleaned
            self.update()

    def set_karaoke_color(self, hex_color: str) -> None:
        cleaned = normalize_optional_hex_color(hex_color)
        if cleaned != self._karaoke_color_hex:
            self._karaoke_color_hex = cleaned
            self.update()

    def set_transparent_mode(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag != self._transparent_mode:
            self._transparent_mode = flag
            self.update()

    def set_karaoke_sweep(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag != self._karaoke_sweep:
            self._karaoke_sweep = flag
            self.update()

    def set_karaoke_progress(self, progress: float) -> bool:
        clamped = max(0.0, min(1.0, float(progress)))
        if abs(clamped - self._karaoke_progress) >= 0.012 or (
            clamped in (0.0, 1.0) and clamped != self._karaoke_progress
        ):
            self._karaoke_progress = clamped
            if self._karaoke_sweep:
                self.update()
                return True
        return False

    def _make_font(self) -> QFont:
        if self._font_family:
            return QFont(self._font_family)
        return QFont(self.font())

    def set_lines(self, current_text: str, next_text: str) -> bool:
        """Update displayed lines; returns True if text actually changed."""
        cur = current_text or "♪  •  •  •"
        nxt = (next_text or "").strip()
        if cur == self._current_text and nxt == self._next_text:
            return False
        self._current_text = cur
        self._next_text = nxt
        self._layout_cache_key = None
        self.update()
        return True

    def _get_cached_layout(self, w: int, h: int) -> tuple[QFont, QFont, QRect, Optional[QRect], str]:
        """Cache fitted font sizes, bounding rects, and elided next line across 40ms sweep ticks."""
        key = (self._current_text, self._next_text, w, h, self._font_family, self._base_font_size)
        if key == self._layout_cache_key and self._layout_cache_val is not None:
            return self._layout_cache_val

        pad_x = 6
        avail_w = max(40, w - 2 * pad_x)
        has_next = bool(self._next_text)

        base_cur = max(14, min(20, self._base_font_size - 2))
        base_next = max(11, min(14, self._base_font_size - 6))

        next_font = self._make_font()
        next_font.setWeight(QFont.Weight.Medium)
        next_px = max(10, base_next - 1) if len(self._next_text) > 54 else base_next
        next_font.setPixelSize(next_px)
        next_fm = QFontMetrics(next_font)
        next_h = (next_fm.height() + 2) if has_next else 0
        gap = 4 if has_next else 0
        max_cur_h = max(22, h - next_h - gap - 4)

        cur_font = self._make_font()
        cur_font.setWeight(QFont.Weight.Bold)
        wrap_flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextWordWrap)
        chosen_cur_h = max_cur_h
        for px in range(base_cur, 11, -1):
            cur_font.setPixelSize(px)
            fm = QFontMetrics(cur_font)
            bounds = fm.boundingRect(QRect(0, 0, avail_w, 400), wrap_flags, self._current_text)
            chosen_cur_h = bounds.height()
            if chosen_cur_h <= max_cur_h:
                break

        cur_draw_h = min(chosen_cur_h + 2, max_cur_h)
        total_h = cur_draw_h + gap + next_h
        top_y = max(0, (h - total_h) // 2)
        cur_rect = QRect(pad_x, top_y, avail_w, cur_draw_h)
        if has_next:
            elided_next = next_fm.elidedText(self._next_text, Qt.TextElideMode.ElideRight, avail_w)
            nxt_rect: Optional[QRect] = QRect(pad_x, top_y + cur_draw_h + gap, avail_w, next_h)
        else:
            elided_next = ""
            nxt_rect = None

        val = (cur_font, next_font, cur_rect, nxt_rect, elided_next)
        self._layout_cache_key = key
        self._layout_cache_val = val
        return val

    def paintEvent(self, _event) -> None:
        w = self.width()
        h = self.height()
        if w <= 8 or h <= 8:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        cur_font, next_font, cur_rect, nxt_rect, elided_next = self._get_cached_layout(w, h)

        tr, tg, tb = hex_to_rgb(self._text_color_hex)
        luma = 0.2126 * tr + 0.7152 * tg + 0.0722 * tb
        sr, sg, sb = (255, 255, 255) if luma < 65.0 else (0, 0, 0)

        # Draw active lyric line (with karaoke sweep highlight and/or transparent outline)
        painter.setFont(cur_font)
        cur_flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap)
        sh_offsets = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, 2), (0, 2), (1, 2))
        if self._karaoke_sweep and self._karaoke_progress > 0.0:
            unsung_col, sung_col = compute_karaoke_colors(
                self._text_color_hex,
                self._accent_hex,
                self._transparent_mode,
                self._karaoke_color_hex,
            )
            sh_col = QColor(sr, sg, sb, 220) if self._transparent_mode else None
            draw_karaoke_wrapped_text(
                painter,
                cur_rect,
                self._current_text,
                cur_font,
                self._karaoke_progress,
                unsung_col,
                sung_col,
                shadow_color=sh_col,
                shadow_offsets=sh_offsets if self._transparent_mode else (),
            )
        else:
            if self._transparent_mode:
                painter.setPen(QColor(sr, sg, sb, 220))
                for dx, dy in sh_offsets:
                    painter.drawText(cur_rect.translated(dx, dy), cur_flags, self._current_text)
            painter.setPen(QColor(tr, tg, tb, 255 if self._transparent_mode else 250))
            painter.drawText(cur_rect, cur_flags, self._current_text)

        # Draw upcoming lyric line (elided cleanly to 1 line so it never overflows)
        if nxt_rect is not None and elided_next:
            painter.setFont(next_font)
            nxt_flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            if self._transparent_mode:
                painter.setPen(QColor(sr, sg, sb, 200))
                for dx, dy in ((-1, 0), (1, 0), (0, 1), (0, 2)):
                    painter.drawText(nxt_rect.translated(dx, dy), nxt_flags, elided_next)
            painter.setPen(QColor(tr, tg, tb, 215 if self._transparent_mode else 165))
            painter.drawText(nxt_rect, nxt_flags, elided_next)


def _is_interactive_widget(widget: Optional[QWidget], root: QWidget) -> bool:
    """Return True if ``widget`` (or an ancestor inside ``root``) handles clicks/scrolls."""
    interactive_types = (
        QAbstractButton,
        QAbstractSlider,
        QScrollBar,
        QPlainTextEdit,
        QSizeGrip,
        QLineEdit,
        QComboBox,
        LyricLineLabel,
    )
    curr = widget
    while curr is not None and curr is not root:
        if isinstance(curr, interactive_types):
            return True
        curr = curr.parentWidget()
    return False


class ListeningPulseWidget(QWidget):
    """Animated ambient status dot that pulses with concentric ripples while listening."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(22, 22)
        self._listening = False
        self._phase = 0.0
        self._accent_color = QColor("#38BDF8")
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def set_accent_color(self, hex_color: str) -> None:
        self._accent_color = QColor(hex_color)
        self.update()

    def set_listening(self, listening: bool) -> None:
        self._listening = listening
        if listening:
            self._phase = 0.0
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.045) % 1.0
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0

        if self._listening:
            # Two staggered amber ripple rings
            for offset in (0.0, 0.5):
                p = (self._phase + offset) % 1.0
                radius = 4.0 + p * 6.5
                alpha = int((1.0 - p) * 180)
                ring_color = QColor(245, 158, 11, alpha)
                painter.setPen(QPen(ring_color, 1.6))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QRectF(cx - radius, cy - radius, radius * 2, radius * 2))

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#F59E0B"))
            painter.drawEllipse(QRectF(cx - 4.0, cy - 4.0, 8.0, 8.0))
        else:
            # Calm accent-colored glow dot
            glow = QColor(self._accent_color)
            glow.setAlpha(60)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(glow)
            painter.drawEllipse(QRectF(cx - 7.0, cy - 7.0, 14.0, 14.0))
            painter.setBrush(self._accent_color)
            painter.drawEllipse(QRectF(cx - 3.8, cy - 3.8, 7.6, 7.6))


class ElidedLabel(QLabel):
    """QLabel that gracefully elides overflowing single-line text with an ellipsis (…)."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self.setMinimumWidth(10)
        super().setText(text)

    def setText(self, text: str) -> None:
        self._full_text = text or ""
        self._update_elided()

    def text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        avail = max(20, self.width() - 2)
        elided = self.fontMetrics().elidedText(
            self._full_text,
            Qt.TextElideMode.ElideRight,
            avail,
        )
        super().setText(elided)


class AudioLevelBar(QWidget):
    """Slim real-time animated audio input level meter shown while capturing."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(6)
        self._level = 0.0
        self._display_level = 0.0
        self._accent = QColor("#F59E0B")
        self._decay_timer = QTimer(self)
        self._decay_timer.setInterval(33)
        self._decay_timer.timeout.connect(self._tick)

    def set_level(self, value: float) -> None:
        self._level = max(0.0, min(1.0, float(value)))
        if self._level > self._display_level:
            self._display_level = self._level
        if not self._decay_timer.isActive():
            self._decay_timer.start()
        self.update()

    def reset(self) -> None:
        self._level = 0.0
        self._display_level = 0.0
        self._decay_timer.stop()
        self.update()

    def _tick(self) -> None:
        self._display_level = self._display_level * 0.82 + self._level * 0.18
        if self._display_level < 0.01 and self._level < 0.01:
            self._display_level = 0.0
            self._decay_timer.stop()
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        r = h / 2.0

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 24))
        painter.drawRoundedRect(QRectF(0, 0, w, h), r, r)

        fill_w = max(0.0, w * self._display_level)
        if fill_w >= 2.0:
            grad = QLinearGradient(0, 0, w, 0)
            grad.setColorAt(0.0, QColor("#38BDF8"))
            grad.setColorAt(0.6, QColor("#F59E0B"))
            grad.setColorAt(1.0, QColor("#F43F5E"))
            painter.setBrush(QBrush(grad))
            painter.drawRoundedRect(QRectF(0, 0, fill_w, h), r, r)


class IdentifyWorker(QThread):
    """Background worker for audio capture -> multi-engine recognition -> cover art + lyrics."""

    stage_changed = Signal(str)
    level_changed = Signal(float)
    download_progress = Signal(float, float, float)  # (fraction 0..1 or <0 to hide, dl_mb, total_mb)
    track_identified = Signal(object, float, str, str)  # (TrackInfo, capture_started_at, status_note, source)
    cover_art_loaded = Signal(bytes)
    toast_ready = Signal(object, bytes)  # (TrackInfo, cover_art_bytes)
    lyrics_loaded = Signal(object)  # LyricsResult
    failed = Signal(str, str)  # (title, detail)

    def __init__(
        self,
        source: AudioSourceMode,
        duration_sec: float,
        process_name: str = "Discord.exe",
        recognition_config: Optional[RecognitionConfig] = None,
        translation_target: str = "off",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._source = source
        self._duration_sec = duration_sec
        self._process_name = process_name or "Discord.exe"
        self._recognition_config = recognition_config or RecognitionConfig()
        self._translation_target = translation_target or "off"
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        source_label = (
            self._process_name
            if self._source in (AudioSourceMode.PROCESS, AudioSourceMode.DISCORD)
            else "System Audio"
        )
        self.stage_changed.emit(f"Listening ({source_label})...")

        try:
            track: Optional[TrackInfo] = None
            pre_lyrics: Optional[LyricsResult] = None
            matched_started_at = 0.0
            matched_note = ""
            matched_source = self._source.value

            with LiveAudioRecorder(
                source=self._source,
                process_name=self._process_name,
                on_level=self.level_changed.emit,
            ) as recorder:
                early_sec = 4.0
                early_checked = False
                # Stage 1 (Progressive Early-Exit): if target capture >= 6.0s and Shazam isn't
                # cooling down from a 429, quick-check at 4.0s while recording continues uninterrupted.
                if self._duration_sec >= 6.0 and not should_skip_early_shazam_probe():
                    if not recorder.wait_until_elapsed(early_sec, self._cancel_event):
                        return
                    early_snap = recorder.snapshot_wav()
                    try:
                        if not early_snap.is_silent:
                            early_checked = True
                            self.stage_changed.emit("Quick-checking Shazam (4s)...")
                            try:
                                early_track = recognize_wav(
                                    early_snap.wav_path,
                                    cancel_event=self._cancel_event,
                                    timeout_sec=5.5,
                                )
                            except ShazamRateLimitError:
                                # Cooldown is now active -> Stage 2 will go straight to Vocal AI
                                early_track = None
                            if early_track is not None:
                                track = early_track
                                matched_started_at = early_snap.capture_started_at
                                matched_note = early_snap.status_note
                                matched_source = early_snap.source_used.value
                    finally:
                        cleanup_wav_file(early_snap.wav_path)

                # Stage 2: If early check missed (or Shazam is cooling down), finish full 8s buffer
                # and run at most 1 more Shazam call (never 3!) + free offline Vocal AI fallback.
                if track is None:
                    if self._cancel_event.is_set():
                        return
                    if early_checked:
                        self.stage_changed.emit(f"Listening deeper ({source_label})...")
                    # Honor Shazam's retryms (~5.2s) between Stage 1 and Stage 2 so the
                    # Stage 2 L-R / deep retry doesn't get HTTP 429 rate-limited!
                    target_elapsed = self._duration_sec
                    if early_checked and not is_shazam_rate_limited():
                        wait_more = shazam_retry_wait_remaining()
                        if wait_more > 0.0:
                            min_target = (time.monotonic() - recorder.capture_started_at) + wait_more
                            target_elapsed = max(target_elapsed, min_target)
                    if not recorder.wait_until_elapsed(target_elapsed, self._cancel_event):
                        return

                    snap = recorder.snapshot_wav()
                    side_wav: Optional[str] = None
                    try:
                        if snap.is_silent:
                            note = snap.status_note or "Play music on your active output device and try again."
                            self.failed.emit("No audio detected", note)
                            return

                        # Extract lossless float32 L-R voice-cancelled WAV directly from RAM buffer
                        side_wav = recorder.snapshot_side_wav(require_mono_dominance=early_checked)
                        track, pre_lyrics = recognize_with_fallback(
                            snap.wav_path,
                            config=self._recognition_config,
                            cancel_event=self._cancel_event,
                            on_stage=self.stage_changed.emit,
                            on_download_progress=self.download_progress.emit,
                            timeout_sec=8.0,
                            prefer_side_channel_if_voice=early_checked,
                            allow_extra_shazam_retry=not early_checked,
                            precomputed_side_wav=side_wav,
                        )
                        matched_started_at = snap.capture_started_at
                        matched_note = snap.status_note
                        matched_source = snap.source_used.value
                    finally:
                        cleanup_wav_file(snap.wav_path)
                        cleanup_wav_file(side_wav)

            if self._cancel_event.is_set():
                return

            if track is None:
                detail = (
                    "Neither Shazam nor the local Vocal AI matched this clip. "
                    "Try again during a clear vocal/chorus section, or click Search Song."
                )
                self.failed.emit("Couldn't identify track", detail)
                return

            # Emit track immediately so sync timer & header update right away
            self.track_identified.emit(
                track,
                matched_started_at,
                matched_note,
                matched_source,
            )

            # Fetch cover art AND synced lyrics in parallel so lyrics never wait on art downloads
            if pre_lyrics is None:
                self.stage_changed.emit("Fetching synced lyrics...")

            def _fetch_art() -> bytes:
                art_url = track.cover_art_url
                if not art_url and not self._cancel_event.is_set():
                    art_url = fetch_cover_art_url(track.title, track.artist)
                    if art_url:
                        track.cover_art_url = art_url
                if art_url and not self._cancel_event.is_set():
                    return self._download_cover_art(art_url) or b""
                return b""

            def _fetch_lyrics() -> LyricsResult:
                res = pre_lyrics if pre_lyrics is not None else LyricsFetcher().fetch(track)
                precompute_romanization(res)
                return precompute_translation(res, self._translation_target)

            with ThreadPoolExecutor(max_workers=2) as pool:
                art_fut = pool.submit(_fetch_art)
                lyr_fut = pool.submit(_fetch_lyrics)

                lyrics = lyr_fut.result()
                if not self._cancel_event.is_set():
                    self.lyrics_loaded.emit(lyrics)

                art_bytes = art_fut.result()
                if art_bytes and not self._cancel_event.is_set():
                    self.cover_art_loaded.emit(art_bytes)

            if not self._cancel_event.is_set():
                self.toast_ready.emit(track, art_bytes)

        except ShazamRateLimitError as exc:
            self.failed.emit("Shazam rate-limited", str(exc))
        except Exception as exc:
            logger.exception("Identification pipeline error")
            self.failed.emit("Audio capture error", str(exc))

    @staticmethod
    def _download_cover_art(url: str) -> Optional[bytes]:
        try:
            with httpx.Client(
                timeout=6.0,
                headers={"User-Agent": APP_USER_AGENT},
                follow_redirects=True,
            ) as client:
                resp = client.get(url)
                if resp.status_code == 200 and resp.content:
                    return resp.content
        except Exception as exc:
            logger.debug("Cover art download failed: %s", exc)
        return None


class HistoryLyricsWorker(QThread):
    """Background worker that fetches cover art & lyrics for a saved or manual track."""

    cover_art_loaded = Signal(bytes)
    lyrics_loaded = Signal(object)  # LyricsResult

    def __init__(
        self,
        track: TrackInfo,
        fetch_lyrics: bool = True,
        translation_target: str = "off",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._track = track
        self._fetch_lyrics = fetch_lyrics
        self._translation_target = translation_target or "off"

    def run(self) -> None:
        art_url = self._track.cover_art_url
        if not art_url:
            art_url = fetch_cover_art_url(self._track.title, self._track.artist)
            if art_url:
                self._track.cover_art_url = art_url
        if art_url:
            art = IdentifyWorker._download_cover_art(art_url)
            if art:
                self.cover_art_loaded.emit(art)
        if self._fetch_lyrics:
            lyrics = precompute_romanization(LyricsFetcher().fetch(self._track))
            precompute_translation(lyrics, self._translation_target)
            self.lyrics_loaded.emit(lyrics)


class TranslateLyricsWorker(QThread):
    """Lightweight background worker for on-demand live translation when user changes language."""

    translated_ready = Signal(str, list)  # (target_lang, list[str])

    def __init__(
        self,
        lines: list[str],
        target_lang: str,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._lines = list(lines)
        self._target_lang = target_lang

    def run(self) -> None:
        translated = translate_lines(self._lines, self._target_lang)
        self.translated_ready.emit(self._target_lang, translated)


class SyncedUpgradeWorker(QThread):
    """Quietly checks syncedlyrics in the background to upgrade plain lyrics to synced karaoke."""

    upgraded_ready = Signal(str, str, object)  # (title, artist, LyricsResult)

    def __init__(
        self,
        track: TrackInfo,
        translation_target: str = "off",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._track = TrackInfo(
            title=track.title,
            artist=track.artist,
            album=track.album,
            duration_sec=track.duration_sec,
            provider=track.provider,
        )
        self._translation_target = translation_target or "off"
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        if self._cancel_event.is_set():
            return
        try:
            fetcher = LyricsFetcher()
            extra = fetcher._fetch_from_syncedlyrics(self._track)
        except Exception as exc:
            logger.debug("Background synced upgrade failed: %s", exc)
            return
        if self._cancel_event.is_set() or extra is None or not extra.is_synced:
            return
        precompute_romanization(extra)
        precompute_translation(extra, self._translation_target)
        if self._cancel_event.is_set():
            return
        try:
            from ..lyrics import get_shared_lyrics_cache

            get_shared_lyrics_cache().put(
                self._track.title,
                self._track.artist,
                extra,
                duration_sec=extra.duration_sec or self._track.duration_sec,
            )
        except Exception:
            pass
        self.upgraded_ready.emit(self._track.title, self._track.artist, extra)


class SmtcResolveWorker(QThread):
    """Zero-Shazam instant track & synced-lyrics resolver powered by Windows SMTC metadata.

    Falls back automatically to audio capture (Shazam + Vocal AI) whenever SMTC lacks a
    timeline, LRCLIB has no synced match, or the media duration differs by >8s (e.g. a
    YouTube music video with a long cinematic intro).
    """

    # track, cover_bytes (emitted immediately when LRCLIB misses and fallback lyrics are loading)
    preview_ready = Signal(object, bytes)
    # track, capture_started_at, lyrics, cover_bytes, app_id, raw_title, raw_artist, is_playing
    resolved = Signal(object, float, object, bytes, str, str, str, bool)
    fallback_to_audio = Signal(str)

    def __init__(
        self,
        observer: WindowsMediaObserver,
        session_info: SmtcSessionInfo,
        translation_target: str = "off",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._observer = observer
        self._info = session_info
        self._translation_target = translation_target or "off"
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        if self._cancel_event.is_set():
            return

        raw_title = self._info.title
        raw_artist = self._info.artist
        app_id = self._info.app_id
        clean_t, clean_a = parse_smtc_metadata(raw_title, raw_artist)
        if not clean_t or not clean_a:
            self.fallback_to_audio.emit("SMTC metadata incomplete")
            return

        track = TrackInfo(
            title=clean_t,
            artist=clean_a,
            album=self._info.album,
            provider="SMTC",
        )

        # Fast pass (<0.7s): check local cache + LRCLIB and SMTC cover art in parallel.
        # Avoids slow 8-10s syncedlyrics/lyrics.ovh timeouts before deciding whether audio fallback is needed.
        fetcher = LyricsFetcher()
        lyrics = LyricsResult(source="none")
        from_cache = False
        art_bytes = b""
        with ThreadPoolExecutor(max_workers=2) as pool:
            lyrics_fut = pool.submit(fetcher.fetch_fast_lrclib, track, True)
            thumb_fut = pool.submit(read_smtc_thumbnail_bytes, app_id)
            try:
                lyrics, from_cache = lyrics_fut.result()
            except Exception as exc:
                logger.debug("SMTC fast LRCLIB fetch failed: %s", exc)
            try:
                art_bytes = thumb_fut.result()
            except Exception:
                art_bytes = b""

        if self._cancel_event.is_set():
            return

        # Re-read the freshest SMTC timeline right before locking sync
        fresh = self._observer.get_session_by_id(app_id)
        if fresh is not None and is_same_smtc_track(fresh.title, fresh.artist, raw_title, raw_artist):
            active_info = fresh
        else:
            active_info = self._info

        now_mono = time.monotonic()
        live_pos = active_info.estimated_pos_now(now_mono)
        if live_pos is None:
            self.fallback_to_audio.emit("SMTC session has no live timeline")
            return

        smtc_end = float(active_info.end_sec or 0.0)
        # Duration mismatch guard: first retry LRCLIB with the player's actual duration
        # (fixes songs where LRCLIB's default /api/get entry is an 85s teaser instead of the 3:17 album track!).
        # If LRCLIB's best matched record STILL differs by >8s (e.g., YouTube video with a cinematic intro),
        # fall back to audio fingerprinting to measure the true intro offset.
        matched_dur = lyrics.duration_sec or track.duration_sec
        if smtc_end > 0.0 and matched_dur and abs(smtc_end - matched_dur) > 8.0:
            retry_track = TrackInfo(
                title=track.title,
                artist=track.artist,
                album=track.album,
                duration_sec=smtc_end,
                provider=track.provider,
            )
            try:
                retry_lyrics, _ = fetcher.fetch_fast_lrclib(retry_track, use_cache=False)
            except Exception:
                retry_lyrics = LyricsResult(source="none")
            retry_dur = retry_lyrics.duration_sec
            if (
                retry_lyrics.is_synced
                and retry_dur is not None
                and abs(smtc_end - retry_dur) <= 8.0
            ):
                lyrics = retry_lyrics
                track.duration_sec = retry_dur
                matched_dur = retry_dur
                from ..lyrics import get_shared_lyrics_cache

                get_shared_lyrics_cache().put(
                    track.title, track.artist, lyrics, duration_sec=retry_dur
                )
                logger.info(
                    "SMTC duration retry matched exact studio track (%.1fs) for %s",
                    retry_dur,
                    track.display_name,
                )
            else:
                logger.info(
                    "SMTC duration mismatch (player=%.1fs vs studio=%.1fs) for %s — falling back to audio",
                    smtc_end,
                    matched_dur,
                    track.display_name,
                )
                self.fallback_to_audio.emit("Video/studio duration differs — audio syncing")
                return

        if not lyrics.has_lyrics and not lyrics.instrumental:
            # If SMTC has structured music-service metadata (album + duration), we ALREADY know
            # the exact song — don't waste 15s+ re-identifying the same track via Shazam + LRCLIB!
            if bool(self._info.album) and smtc_end > 0.0:
                if from_cache:
                    # 24h negative cache hit -> skip slow syncedlyrics completely!
                    logger.info(
                        "SMTC cached no-lyrics track (%s) — resolved instantly (0 Shazam calls)",
                        track.display_name,
                    )
                else:
                    # Show title, artist & SMTC cover art right away while syncedlyrics searches
                    self.preview_ready.emit(track, art_bytes)
                    extra = fetcher._fetch_from_syncedlyrics(track)
                    if self._cancel_event.is_set():
                        return
                    if extra and extra.has_lyrics:
                        lyrics = extra
                        if track.duration_sec is None:
                            track.duration_sec = smtc_end
                        from ..lyrics import get_shared_lyrics_cache

                        get_shared_lyrics_cache().put(
                            track.title, track.artist, lyrics, duration_sec=track.duration_sec
                        )
                    else:
                        fetcher.record_no_lyrics_cache(track, use_cache=True)
                        logger.info(
                            "SMTC track confirmed (%s) with no lyrics available (0 Shazam calls)",
                            track.display_name,
                        )
            else:
                # Generic browser video (no album tag) with no LRCLIB hit -> fast audio fallback
                self.fallback_to_audio.emit("No LRCLIB match for untagged SMTC video")
                return

        # Refresh timeline once more if syncedlyrics ran so playback position stays accurate
        if not lyrics.is_synced:
            fresh2 = self._observer.get_session_by_id(app_id)
            if fresh2 is not None and is_same_smtc_track(fresh2.title, fresh2.artist, raw_title, raw_artist):
                now_mono = time.monotonic()
                refreshed_pos = fresh2.estimated_pos_now(now_mono)
                if refreshed_pos is not None:
                    live_pos = refreshed_pos
                    active_info = fresh2

        if track.duration_sec is None and smtc_end > 0.0:
            track.duration_sec = smtc_end

        if not art_bytes and not self._cancel_event.is_set():
            art_url = fetch_cover_art_url(track.title, track.artist)
            if art_url:
                track.cover_art_url = art_url
                art_bytes = IdentifyWorker._download_cover_art(art_url)

        if self._cancel_event.is_set():
            return

        precompute_romanization(lyrics)
        precompute_translation(lyrics, self._translation_target)
        track.match_offset = round(live_pos, 3)
        logger.info(
            "SMTC instant resolve (0 Shazam calls): %s @ %.2fs (%s)",
            track.display_name,
            live_pos,
            lyrics.source,
        )
        self.resolved.emit(
            track,
            now_mono,
            lyrics,
            art_bytes,
            app_id,
            raw_title,
            raw_artist,
            active_info.is_playing is not False,
        )


class MainWindow(QWidget):
    """Frameless dark translucent LyricsLarper window with tray icon, history, themes & Overlay Mode."""

    _VIEW_LYRICS = 0
    _VIEW_HISTORY = 1
    _VIEW_SETTINGS = 2
    _VIEW_LYRICS_PICKER = 3
    _VIEW_THEME = 100  # Virtual route: opens Settings on the Appearance tab

    def __init__(
        self,
        hotkey: Optional[str] = None,
        clickthrough_hotkey: Optional[str] = None,
        capture_duration: Optional[float] = None,
        hotkey_override: Optional[str] = None,
        clickthrough_hotkey_override: Optional[str] = None,
        duration_override: Optional[float] = None,
        demo_mode: bool = False,
        start_minimized: bool = False,
        history_path: Optional[Path] = None,
        theme_path: Optional[Path] = None,
        settings_path: Optional[Path] = None,
    ) -> None:
        super().__init__()
        self._demo_mode = demo_mode

        # Persistence stores
        self._settings_store = SettingsStore(path=settings_path)
        self._settings: AppSettings = self._settings_store.load()
        self._history_store = HistoryStore(path=history_path)
        self._nudge_store = NudgeStore()
        self._theme_store = ThemeStore(path=theme_path)
        self._theme_config: ThemeConfig = self._theme_store.load()
        self._base_qss: str = ""
        self._last_cover_colors: Optional[tuple[QColor, QColor]] = None
        self._demo_history_dismissed = False
        self._max_btn_pressed = False
        self._icon_buttons: list[IconButton] = []
        self._hovered_client_widget: Optional[QWidget] = None
        self._app_ico_path: Optional[str] = self._ensure_app_ico()
        self._win32_hicons: tuple[int, int] = (0, 0)

        # Resolve effective hotkeys & capture duration (explicit CLI args override saved settings)
        eff_hotkey = hotkey_override or hotkey or self._settings.identify_hotkey or DEFAULT_HOTKEY
        eff_ct = (
            clickthrough_hotkey_override
            if clickthrough_hotkey_override is not None
            else (clickthrough_hotkey if clickthrough_hotkey is not None else self._settings.clickthrough_hotkey)
        )
        eff_dur = (
            duration_override
            if duration_override is not None
            else (capture_duration if capture_duration is not None else self._settings.capture_duration)
        )

        self._hotkey_str = eff_hotkey
        self._hotkey_pretty = GlobalHotkeyBridge.human_readable(eff_hotkey)
        self._clickthrough_hotkey_str = (eff_ct or "").strip() or None
        self._clickthrough_hotkey_pretty = GlobalHotkeyBridge.human_readable(
            self._clickthrough_hotkey_str
        )
        self._overlay_hotkey_str = (self._settings.overlay_hotkey or "").strip() or None
        self._pause_hotkey_str = (self._settings.pause_hotkey or "").strip() or None
        self._nudge_back_hotkey_str = (self._settings.nudge_back_hotkey or "").strip() or None
        self._nudge_fwd_hotkey_str = (self._settings.nudge_fwd_hotkey or "").strip() or None
        self._capture_duration = max(4.0, min(12.0, float(eff_dur)))

        # Recognition & sync state
        self._identify_lock = threading.Lock()
        self._worker: Optional[IdentifyWorker] = None
        self._smtc_resolve_worker: Optional[SmtcResolveWorker] = None
        self._smtc_fallback_pending: bool = False
        self._history_worker: Optional[HistoryLyricsWorker] = None
        self._translate_worker: Optional[TranslateLyricsWorker] = None
        self._upgrade_worker: Optional[SyncedUpgradeWorker] = None
        self._current_track: Optional[TrackInfo] = None
        self._capture_started_at: float = 0.0
        self._user_nudge_sec: float = 0.0
        self._is_paused: bool = False
        self._paused_at_time: float = 0.0
        self._auto_spot_cooldown_until: float = 0.0
        self._bound_smtc_app_id: Optional[str] = None
        self._last_music_smtc_app_id: Optional[str] = None
        self._bound_smtc_track: Optional[tuple[str, str]] = None
        self._smtc_intro_offset: Optional[float] = None
        self._last_drift_check_mono: float = 0.0
        self._drift_streak: int = 0
        self._drift_streak_sign: int = 0
        self._pending_skip_track: Optional[tuple[str, str]] = None
        self._pending_skip_app_id: Optional[str] = None
        self._pending_skip_waiting_play: bool = False
        self._smtc_skip_retry_count: int = 0
        self._smtc_skip_timer = QTimer(self)
        self._smtc_skip_timer.setSingleShot(True)
        self._smtc_skip_timer.timeout.connect(self._execute_smtc_skip_identify)
        self._target_process: str = self._settings.target_process
        self._source_mode = (
            AudioSourceMode.PROCESS
            if self._settings.audio_source == "process"
            else AudioSourceMode.SYSTEM
        )
        self._proctap_ok = is_proctap_available()

        # Window chrome / mode state
        self._drag_offset: Optional[QPoint] = None
        self._window_hovered: bool = False
        self._overlay_mode = False
        self._overlay_progress: float = 0.0
        self._overlay_progress_px: int = -1
        self._last_timer_text: str = ""
        self._last_applied_qss: str = ""
        self._last_lyric_style_key: Optional[tuple] = None
        self._ui_scale: float = 1.0
        self._content_side_pad: int = 0
        self._theme_save_timer = QTimer(self)
        self._theme_save_timer.setSingleShot(True)
        self._theme_save_timer.setInterval(300)
        self._theme_save_timer.timeout.connect(self._flush_theme_save)
        self._click_through = False
        self._always_on_top = False
        self._pre_overlay_size = (460, 600)
        self._pre_overlay_pos: Optional[QPoint] = None
        self._pre_overlay_pin = False
        self._active_game_profile: Optional[GameOverlayProfile] = None
        self._current_overlay_app_key: Optional[str] = None
        self._pre_game_overlay_mode: bool = False
        self._pre_game_was_hidden: bool = False
        self._pre_game_click_through: bool = False
        self._quitting = False

        # Dynamic ambient gradient state initialized from active theme preset
        preset = self._theme_config.preset_obj
        self._ambient_c1 = QColor(*preset.primary_rgb)
        self._ambient_c2 = QColor(*preset.secondary_rgb)
        self._target_c1 = QColor(*preset.primary_rgb)
        self._target_c2 = QColor(*preset.secondary_rgb)
        self._color_anim_timer = QTimer(self)
        self._color_anim_timer.setInterval(25)
        self._color_anim_timer.timeout.connect(self._step_ambient_colors)

        # Real-time 40ms lyric sync clock
        self._sync_timer = QTimer(self)
        self._sync_timer.setInterval(40)
        self._sync_timer.timeout.connect(self._on_sync_tick)

        self._setup_window()
        self._load_base_stylesheet()
        self._build_ui()
        self._setup_notifier()
        self._setup_tray()
        self._setup_hotkey()
        self._setup_media_observer()
        self._setup_game_watcher()
        self._restore_persisted_state()
        self.apply_theme(self._theme_config, persist=False)
        self._refresh_history_panel()

        if demo_mode:
            QTimer.singleShot(120, self.load_demo_track)
        else:
            # Auto-load already-playing music when both Auto-Spot and SMTC are enabled
            QTimer.singleShot(1200, self._maybe_auto_spot_initial_smtc)
            # Silent background check for GitHub Releases shortly after launch (never blocks startup)
            QTimer.singleShot(3500, self._run_silent_startup_update_check)

        if start_minimized:
            self.hide()
        else:
            self.show()

    # ------------------------------------------------------------------
    # Window & UI Construction
    # ------------------------------------------------------------------

    def _setup_window(self) -> None:
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(create_tray_icon(listening=False))
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowSystemMenuHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.resize(490, 610)
        self.setMinimumSize(420, 440)

    def _load_base_stylesheet(self) -> None:
        qss_path = Path(__file__).with_name("styles.qss")
        if not qss_path.exists():
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                qss_path = Path(meipass) / "lyricslarper" / "ui" / "styles.qss"
        if qss_path.exists():
            try:
                self._base_qss = qss_path.read_text(encoding="utf-8")
            except Exception as exc:
                logger.warning("Failed to load styles.qss: %s", exc)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 16)
        outer.setSpacing(0)
        self._outer_layout = outer

        self._mode_stack = QStackedWidget(self)
        outer.addWidget(self._mode_stack, 1)

        # ---- Page 0: Full Mode (Minimal Apple Music / Fluent Glass Layout) ----
        full_page = QWidget(self)
        self._full_page = full_page
        full_layout = QVBoxLayout(full_page)
        full_layout.setContentsMargins(0, 0, 0, 0)
        full_layout.setSpacing(12)

        # 1. Airy Top Bar: Brand + Single Source Pill | Ghost Icon Controls
        title_bar = QWidget(full_page)
        title_bar.setObjectName("TitleBar")
        title_bar.setFixedHeight(32)
        tb_sp = title_bar.sizePolicy()
        tb_sp.setRetainSizeWhenHidden(True)
        title_bar.setSizePolicy(tb_sp)
        self._title_bar = title_bar
        title_row = QHBoxLayout(title_bar)
        title_row.setContentsMargins(2, 0, 0, 0)
        title_row.setSpacing(4)

        self._pulse = ListeningPulseWidget(title_bar)
        title_row.addWidget(self._pulse)

        app_title = QLabel(APP_NAME, title_bar)
        app_title.setObjectName("AppTitle")
        title_row.addWidget(app_title)

        title_row.addSpacing(4)

        # Single compact Source selector pill (replaces 3 crowded widgets)
        self._source_pill_btn = QPushButton("System  ▾", title_bar)
        self._source_pill_btn.setObjectName("SourcePillBtn")
        self._source_pill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._source_pill_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._source_pill_btn.setToolTip("Switch between System Audio and per-app capture")
        self._source_menu = QMenu(self)
        self._source_menu.aboutToShow.connect(self._populate_source_menu)
        self._source_menu.aboutToHide.connect(self._sync_hover_after_menu)
        self._source_pill_btn.setMenu(self._source_menu)
        title_row.addWidget(self._source_pill_btn)

        title_row.addStretch(1)

        self._history_btn = IconButton(
            "history", "Song History", size=28, icon_size=15, checkable=True, parent=title_bar
        )
        self._history_btn.clicked.connect(
            lambda checked: self.set_active_view(self._VIEW_HISTORY if checked else self._VIEW_LYRICS)
        )
        title_row.addWidget(self._history_btn)

        self._settings_btn = IconButton(
            "settings",
            "Settings & Theme Customization",
            size=28,
            icon_size=15,
            checkable=True,
            parent=title_bar,
        )
        self._settings_btn.clicked.connect(
            lambda checked: self.set_active_view(self._VIEW_SETTINGS if checked else self._VIEW_LYRICS)
        )
        title_row.addWidget(self._settings_btn)

        sep1 = QFrame(title_bar)
        sep1.setObjectName("TitleSep")
        title_row.addWidget(sep1)

        self._pin_btn = IconButton(
            "pin", "Always on Top", size=28, icon_size=15, checkable=True, parent=title_bar
        )
        self._pin_btn.toggled.connect(self.set_always_on_top)
        title_row.addWidget(self._pin_btn)

        self._overlay_btn = IconButton(
            "overlay",
            "Compact 2-Line Overlay Mode",
            size=28,
            icon_size=15,
            checkable=True,
            parent=title_bar,
        )
        self._overlay_btn.toggled.connect(self.set_overlay_mode)
        title_row.addWidget(self._overlay_btn)

        sep2 = QFrame(title_bar)
        sep2.setObjectName("TitleSep")
        title_row.addWidget(sep2)

        self._min_btn = IconButton(
            "minimize", "Minimize to System Tray", size=28, icon_size=15, parent=title_bar
        )
        self._min_btn.clicked.connect(self.minimize_to_tray)
        title_row.addWidget(self._min_btn)

        self._max_btn = IconButton(
            "maximize",
            "Maximize / Restore (hover for Windows 11 Snap Layouts)",
            size=28,
            icon_size=15,
            parent=title_bar,
        )
        self._max_btn.clicked.connect(self.toggle_maximize)
        title_row.addWidget(self._max_btn)

        self._close_btn = IconButton(
            "close",
            "Hide to Tray (use tray menu → Quit to exit)",
            size=28,
            icon_size=15,
            danger_hover=True,
            parent=title_bar,
        )
        self._close_btn.clicked.connect(self.minimize_to_tray)
        title_row.addWidget(self._close_btn)

        full_layout.addWidget(title_bar)

        # Centered responsive body wrapper (keeps title bar full-width while centering content on wide/fullscreen displays)
        self._full_body_wrap = QWidget(full_page)
        self._full_body_layout = QVBoxLayout(self._full_body_wrap)
        self._full_body_layout.setContentsMargins(0, 0, 0, 0)
        self._full_body_layout.setSpacing(12)
        full_layout.addWidget(self._full_body_wrap, 1)

        # 2. Clean Now-Playing Card (Cover Art + Track Meta + Hero Spot Pill + ••• Menu)
        np_card = QFrame(self._full_body_wrap)
        np_card.setObjectName("NowPlayingCard")
        np_sp = np_card.sizePolicy()
        np_sp.setRetainSizeWhenHidden(True)
        np_card.setSizePolicy(np_sp)
        self._np_card = np_card
        track_row = QHBoxLayout(np_card)
        track_row.setContentsMargins(10, 10, 10, 10)
        track_row.setSpacing(12)

        self._cover_label = QLabel(np_card)
        self._cover_label.setObjectName("CoverArtLabel")
        self._cover_label.setFixedSize(56, 56)
        self._cover_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._cover_label.setPixmap(
            render_vector_icon("wave", color="#94A3B8", size=24).pixmap(24, 24)
        )
        track_row.addWidget(self._cover_label)

        meta_col = QVBoxLayout()
        meta_col.setContentsMargins(0, 0, 0, 0)
        meta_col.setSpacing(2)
        meta_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self._track_title_label = ElidedLabel("Ready to listen", np_card)
        self._track_title_label.setObjectName("TrackTitle")
        meta_col.addWidget(self._track_title_label)

        self._track_artist_label = ElidedLabel(
            f"Press {self._hotkey_pretty} or click Spot", np_card
        )
        self._track_artist_label.setObjectName("TrackArtist")
        meta_col.addWidget(self._track_artist_label)

        self._track_album_label = ElidedLabel("", np_card)
        self._track_album_label.setObjectName("TrackAlbum")
        self._track_album_label.setVisible(False)
        meta_col.addWidget(self._track_album_label)

        track_row.addLayout(meta_col, 1)

        # Hero Spot CTA + single ••• overflow actions button
        self._identify_btn = QPushButton(" Spot", np_card)
        self._identify_btn.setObjectName("IdentifyBtn")
        self._identify_btn.setIcon(render_vector_icon("wave", color="#FFFFFF", size=15))
        self._identify_btn.setIconSize(QSize(15, 15))
        self._identify_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._identify_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._identify_btn.setToolTip(f"Identify playing audio ({self._hotkey_pretty})")
        self._identify_btn.clicked.connect(self.trigger_identify)
        track_row.addWidget(self._identify_btn)

        self._cancel_btn = QPushButton("Cancel", np_card)
        self._cancel_btn.setObjectName("CancelBtn")
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._cancel_btn.setToolTip("Cancel active audio capture")
        self._cancel_btn.setVisible(False)
        self._cancel_btn.clicked.connect(self.cancel_identify)
        track_row.addWidget(self._cancel_btn)

        self._more_btn = IconButton(
            "more", "Track Actions (Search Song, Copy, Open in Spotify/YouTube)", size=32, icon_size=16, parent=np_card
        )
        self._more_btn.setEnabled(True)
        self._more_menu = QMenu(self)
        self._more_menu.aboutToHide.connect(self._sync_hover_after_menu)

        self._act_switch_lyrics = QAction("Search Song / Switch Lyrics...", self)
        self._act_switch_lyrics.triggered.connect(self.open_lyrics_picker)
        self._more_menu.addAction(self._act_switch_lyrics)

        self._more_menu.addSeparator()

        self._act_copy_track = QAction("Copy Track Name", self)
        self._act_copy_track.setEnabled(False)
        self._act_copy_track.triggered.connect(self.copy_current_track)
        self._more_menu.addAction(self._act_copy_track)

        self._act_copy_lyrics = QAction("Copy Full Lyrics", self)
        self._act_copy_lyrics.setEnabled(False)
        self._act_copy_lyrics.triggered.connect(self.copy_current_lyrics)
        self._more_menu.addAction(self._act_copy_lyrics)

        self._more_menu.addSeparator()

        self._open_shazam_act = QAction("Open Track Link", self)
        self._open_shazam_act.setEnabled(False)
        self._open_shazam_act.triggered.connect(self.open_current_link)
        self._more_menu.addAction(self._open_shazam_act)

        self._open_spotify_act = QAction("Search on Spotify", self)
        self._open_spotify_act.setEnabled(False)
        self._open_spotify_act.triggered.connect(lambda: self.open_music_search("spotify"))
        self._more_menu.addAction(self._open_spotify_act)

        self._open_youtube_act = QAction("Search on YouTube", self)
        self._open_youtube_act.setEnabled(False)
        self._open_youtube_act.triggered.connect(lambda: self.open_music_search("youtube"))
        self._more_menu.addAction(self._open_youtube_act)

        self._more_btn.clicked.connect(self._show_more_menu)
        track_row.addWidget(self._more_btn)

        self._full_body_layout.addWidget(np_card)

        # Live audio input level meter (visible only while listening)
        self._level_bar = AudioLevelBar(self._full_body_wrap)
        self._level_bar.setVisible(False)
        self._full_body_layout.addWidget(self._level_bar)

        # Compact AI model download progress bar (visible only during one-time model download)
        self._dl_progress_box = QWidget(self._full_body_wrap)
        dl_box_layout = QVBoxLayout(self._dl_progress_box)
        dl_box_layout.setContentsMargins(2, 0, 2, 2)
        dl_box_layout.setSpacing(4)

        self._dl_progress_lbl = QLabel("Downloading Vocal AI model...", self._dl_progress_box)
        self._dl_progress_lbl.setObjectName("DownloadStatusLabel")
        dl_box_layout.addWidget(self._dl_progress_lbl)

        self._dl_progress_bar = QProgressBar(self._dl_progress_box)
        self._dl_progress_bar.setObjectName("ModelDownloadBar")
        self._dl_progress_bar.setRange(0, 100)
        self._dl_progress_bar.setValue(0)
        self._dl_progress_bar.setTextVisible(False)
        dl_box_layout.addWidget(self._dl_progress_bar)

        self._dl_progress_box.setVisible(False)
        self._full_body_layout.addWidget(self._dl_progress_box)

        # 3. Expansive Main Content Area: Lyrics / History / Theme / Settings / Lyrics Picker
        self._content_stack = QStackedWidget(self._full_body_wrap)

        self._lyrics_widget = LyricsWidget(self._content_stack)
        self._lyrics_widget.set_romanization_mode(self._settings.romanization_mode)
        self._lyrics_widget.set_translation_target(self._settings.translation_target)
        self._lyrics_widget.set_plain_auto_scroll(self._settings.plain_auto_scroll)
        self._lyrics_widget.set_message_icon(render_app_badge_pixmap(84, listening=False, radius=20))
        self._lyrics_widget.line_clicked.connect(self._on_lyric_line_clicked)
        self._lyrics_widget.active_lines_changed.connect(self._on_overlay_lines_changed)
        self._lyrics_widget.search_requested.connect(self.open_lyrics_picker)
        self._content_stack.addWidget(self._lyrics_widget)

        self._history_panel = HistoryPanel(self._content_stack)
        self._history_panel.back_requested.connect(lambda: self.set_active_view(self._VIEW_LYRICS))
        self._history_panel.load_entry_lyrics.connect(self._on_history_entry_open_lyrics)
        self._history_panel.clear_requested.connect(self._on_history_clear)
        self._history_panel.delete_entry_requested.connect(self._on_history_delete)
        self._history_panel.status_message.connect(self._set_status)
        self._content_stack.addWidget(self._history_panel)

        self._settings_panel = SettingsPanel(self._settings, self._theme_config, self._content_stack)
        self._theme_panel = self._settings_panel.theme_panel
        self._settings_panel.theme_changed.connect(lambda cfg: self.apply_theme(cfg, persist=True))
        self._settings_panel.settings_changed.connect(self.apply_settings)
        self._settings_panel.hotkeys_apply_requested.connect(self.rebind_hotkeys)
        self._settings_panel.back_requested.connect(lambda: self.set_active_view(self._VIEW_LYRICS))
        self._settings_panel.switch_to_theme.connect(lambda: self.set_active_view(self._VIEW_THEME))
        self._settings_panel.status_message.connect(self._set_status)
        self._settings_panel.relaunch_requested.connect(self.relaunch_application)
        self._settings_panel.quit_for_update_requested.connect(self.quit_application)
        self._settings_panel.update_available.connect(self._on_update_available_badge)
        self._content_stack.addWidget(self._settings_panel)

        self._lyrics_picker_panel = LyricsPickerPanel(self._content_stack)
        self._lyrics_picker_panel.candidate_selected.connect(self._on_lyrics_candidate_selected)
        self._lyrics_picker_panel.back_requested.connect(lambda: self.set_active_view(self._VIEW_LYRICS))
        self._content_stack.addWidget(self._lyrics_picker_panel)

        self._content_stack.setCurrentIndex(self._VIEW_LYRICS)
        self._full_body_layout.addWidget(self._content_stack, 1)

        # 4. Floating Bottom Playback & Sync Dock (Apple Music / Cider Island style)
        dock = QFrame(self._full_body_wrap)
        dock.setObjectName("PlaybackDock")
        dock.setFixedHeight(44)
        dock_sp = dock.sizePolicy()
        dock_sp.setRetainSizeWhenHidden(True)
        dock.setSizePolicy(dock_sp)
        self._footer_dock = dock
        footer_row = QHBoxLayout(dock)
        footer_row.setContentsMargins(8, 6, 8, 6)
        footer_row.setSpacing(8)

        self._play_pause_btn = IconButton(
            "pause",
            "Pause / Resume lyric sync clock (Space)",
            size=32,
            icon_size=14,
            filled_primary=True,
            parent=dock,
        )
        self._play_pause_btn.setEnabled(False)
        self._play_pause_btn.clicked.connect(self.toggle_pause_sync)
        footer_row.addWidget(self._play_pause_btn)

        self._timer_label = QLabel("0:00", dock)
        self._timer_label.setObjectName("TimerLabel")
        footer_row.addWidget(self._timer_label)

        self._unsynced_badge_btn = QPushButton("Unsynced", dock)
        self._unsynced_badge_btn.setObjectName("HistoryMiniBtn")
        self._unsynced_badge_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._unsynced_badge_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._unsynced_badge_btn.setToolTip(
            "No synced timestamps for this version — click to switch lyrics"
        )
        self._unsynced_badge_btn.setVisible(False)
        self._unsynced_badge_btn.clicked.connect(self.open_lyrics_picker)
        footer_row.addWidget(self._unsynced_badge_btn)

        self._status_label = ElidedLabel(self._hotkey_pretty, dock)
        self._status_label.setObjectName("StatusLabel")
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        footer_row.addWidget(self._status_label, 1)

        nudge_capsule = QFrame(dock)
        nudge_capsule.setObjectName("NudgeCapsule")
        nudge_layout = QHBoxLayout(nudge_capsule)
        nudge_layout.setContentsMargins(2, 2, 2, 2)
        nudge_layout.setSpacing(0)

        self._nudge_back_btn = QPushButton("-0.5s", nudge_capsule)
        self._nudge_back_btn.setObjectName("NudgeBtn")
        self._nudge_back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._nudge_back_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._nudge_back_btn.setToolTip("Shift lyrics 0.5s earlier")
        self._nudge_back_btn.setEnabled(False)
        self._nudge_back_btn.clicked.connect(lambda: self.nudge_sync(-0.5))
        nudge_layout.addWidget(self._nudge_back_btn)

        self._offset_badge_btn = QPushButton("0.0s", nudge_capsule)
        self._offset_badge_btn.setObjectName("OffsetBadgeBtn")
        self._offset_badge_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._offset_badge_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._offset_badge_btn.setToolTip("Current sync nudge (click to reset to 0.0s)")
        self._offset_badge_btn.setEnabled(False)
        self._offset_badge_btn.clicked.connect(self.reset_sync_nudge)
        nudge_layout.addWidget(self._offset_badge_btn)

        self._nudge_fwd_btn = QPushButton("+0.5s", nudge_capsule)
        self._nudge_fwd_btn.setObjectName("NudgeBtn")
        self._nudge_fwd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._nudge_fwd_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._nudge_fwd_btn.setToolTip("Shift lyrics 0.5s later")
        self._nudge_fwd_btn.setEnabled(False)
        self._nudge_fwd_btn.clicked.connect(lambda: self.nudge_sync(0.5))
        nudge_layout.addWidget(self._nudge_fwd_btn)

        footer_row.addWidget(nudge_capsule)
        self._full_body_layout.addWidget(dock)

        self._mode_stack.addWidget(full_page)

        # ---- Page 1: Compact 2-line Gaming Overlay Mode ----
        overlay_page = QWidget(self)
        self._overlay_page = overlay_page
        self._overlay_page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        overlay_layout = QVBoxLayout(overlay_page)
        overlay_layout.setContentsMargins(6, 0, 6, 0)
        overlay_layout.setSpacing(2)

        self._ov_top_bar = QWidget(overlay_page)
        ov_top_sp = self._ov_top_bar.sizePolicy()
        ov_top_sp.setRetainSizeWhenHidden(True)
        self._ov_top_bar.setSizePolicy(ov_top_sp)
        ov_top = QHBoxLayout(self._ov_top_bar)
        ov_top.setContentsMargins(0, 0, 0, 0)
        ov_top.setSpacing(6)

        self._ov_pulse = ListeningPulseWidget(self._ov_top_bar)
        ov_top.addWidget(self._ov_pulse)

        self._ov_track_label = ElidedLabel(f"{APP_NAME} Overlay", self._ov_top_bar)
        self._ov_track_label.setObjectName("OverlayTrackMeta")
        ov_top.addWidget(self._ov_track_label, 1)

        # Hover-only micro sync nudge pills (hidden until cursor hovers over Overlay)
        self._ov_nudge_widget = QWidget(self._ov_top_bar)
        ov_nudge_layout = QHBoxLayout(self._ov_nudge_widget)
        ov_nudge_layout.setContentsMargins(0, 0, 0, 0)
        ov_nudge_layout.setSpacing(3)

        self._ov_nudge_back_btn = QPushButton("-0.5s", self._ov_nudge_widget)
        self._ov_nudge_back_btn.setObjectName("OverlayNudgeBtn")
        self._ov_nudge_back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ov_nudge_back_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._ov_nudge_back_btn.setToolTip("Shift lyrics 0.5s earlier")
        self._ov_nudge_back_btn.clicked.connect(lambda: self.nudge_sync(-0.5))
        ov_nudge_layout.addWidget(self._ov_nudge_back_btn)

        self._ov_nudge_fwd_btn = QPushButton("+0.5s", self._ov_nudge_widget)
        self._ov_nudge_fwd_btn.setObjectName("OverlayNudgeBtn")
        self._ov_nudge_fwd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ov_nudge_fwd_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._ov_nudge_fwd_btn.setToolTip("Shift lyrics 0.5s later")
        self._ov_nudge_fwd_btn.clicked.connect(lambda: self.nudge_sync(0.5))
        ov_nudge_layout.addWidget(self._ov_nudge_fwd_btn)

        self._ov_nudge_widget.setVisible(False)
        ov_top.addWidget(self._ov_nudge_widget)

        ct_hint = (
            f"Press {self._clickthrough_hotkey_pretty} or click System Tray icon to toggle off"
            if self._clickthrough_hotkey_pretty
            else "Click System Tray icon or tray menu to disable"
        )
        self._ov_clickthrough_btn = IconButton(
            "ghost",
            f"Click-Through Ghost Mode ({ct_hint})",
            size=26,
            icon_size=14,
            checkable=True,
            parent=self._ov_top_bar,
        )
        self._ov_clickthrough_btn.toggled.connect(self.set_click_through)
        ov_top.addWidget(self._ov_clickthrough_btn)

        self._ov_expand_btn = IconButton(
            "expand",
            "Return to full lyrics view",
            size=26,
            icon_size=14,
            parent=self._ov_top_bar,
        )
        self._ov_expand_btn.clicked.connect(lambda: self.set_overlay_mode(False))
        ov_top.addWidget(self._ov_expand_btn)

        overlay_layout.addWidget(self._ov_top_bar)

        self._overlay_canvas = OverlayLyricsCanvas(
            f"Press {self._hotkey_pretty} to spot a track", overlay_page
        )
        overlay_layout.addWidget(self._overlay_canvas, 1)

        self._mode_stack.addWidget(overlay_page)
        self._mode_stack.setCurrentIndex(0)

        self._icon_buttons = [
            self._history_btn,
            self._settings_btn,
            self._pin_btn,
            self._overlay_btn,
            self._min_btn,
            self._max_btn,
            self._close_btn,
            self._more_btn,
            self._play_pause_btn,
            self._ov_clickthrough_btn,
            self._ov_expand_btn,
        ]

    def _populate_source_menu(self) -> None:
        self._source_menu.clear()

        sys_act = QAction("System Audio (All Output)", self._source_menu)
        sys_act.setCheckable(True)
        sys_act.setChecked(self._source_mode == AudioSourceMode.SYSTEM)
        sys_act.triggered.connect(lambda: self.set_audio_source(AudioSourceMode.SYSTEM))
        self._source_menu.addAction(sys_act)

        self._source_menu.addSeparator()

        procs = list_running_audio_processes()
        if self._target_process and all(p.lower() != self._target_process.lower() for p in procs):
            procs.insert(0, self._target_process)

        for proc_name in procs[:14]:
            act = QAction(proc_name, self._source_menu)
            act.setCheckable(True)
            act.setChecked(
                self._source_mode == AudioSourceMode.PROCESS
                and proc_name.lower() == self._target_process.lower()
            )
            act.triggered.connect(lambda _checked, p=proc_name: self._select_process_source(p))
            self._source_menu.addAction(act)

    def _select_process_source(self, process_name: str) -> None:
        self._on_target_process_changed(process_name)
        self.set_audio_source(AudioSourceMode.PROCESS)

    def _show_more_menu(self) -> None:
        self._more_btn.clear_hover()
        pos = self._more_btn.mapToGlobal(QPoint(0, self._more_btn.height() + 4))
        self._more_menu.exec(pos)

    def _setup_notifier(self) -> None:
        self._notifier = SongNotifier(self)
        self._notifier.open_lyrics_requested.connect(self.restore_and_focus)
        self._toast_banner = ToastBanner()
        self._toast_banner.open_lyrics_requested.connect(self.restore_and_focus)

    def _setup_tray(self) -> None:
        self._idle_icon = create_tray_icon(listening=False)
        self._listening_icon = create_tray_icon(listening=True)

        self._tray = QSystemTrayIcon(self._idle_icon, self)
        self._tray.setToolTip(f"{APP_NAME} ({self._hotkey_pretty})")
        self._tray.activated.connect(self._on_tray_activated)

        # Parent and retain menu/submenu references on self so Python never GCs them
        self._tray_menu = QMenu(self)
        self._tray_identify_act = QAction(f"Identify Song ({self._hotkey_pretty})", self)
        self._tray_identify_act.triggered.connect(self.trigger_identify)
        self._tray_menu.addAction(self._tray_identify_act)

        self._tray_show_act = QAction("Show / Hide Window", self)
        self._tray_show_act.triggered.connect(self.toggle_visibility)
        self._tray_menu.addAction(self._tray_show_act)

        self._tray_history_act = QAction("Song History", self)
        self._tray_history_act.triggered.connect(lambda: self._open_panel_from_tray(self._VIEW_HISTORY))
        self._tray_menu.addAction(self._tray_history_act)

        self._tray_theme_act = QAction("Customize Theme", self)
        self._tray_theme_act.triggered.connect(lambda: self._open_panel_from_tray(self._VIEW_THEME))
        self._tray_menu.addAction(self._tray_theme_act)

        self._tray_settings_act = QAction("Settings", self)
        self._tray_settings_act.triggered.connect(lambda: self._open_panel_from_tray(self._VIEW_SETTINGS))
        self._tray_menu.addAction(self._tray_settings_act)

        self._tray_menu.addSeparator()

        self._tray_autospot_act = QAction("Auto-Spot Mode", self)
        self._tray_autospot_act.setCheckable(True)
        self._tray_autospot_act.setChecked(self._settings.auto_spot)
        self._tray_autospot_act.toggled.connect(self.set_auto_spot)
        self._tray_menu.addAction(self._tray_autospot_act)

        self._tray_overlay_act = QAction("Overlay Mode (2-Line HUD)", self)
        self._tray_overlay_act.setCheckable(True)
        self._tray_overlay_act.toggled.connect(self.set_overlay_mode)
        self._tray_menu.addAction(self._tray_overlay_act)

        self._tray_transparent_act = QAction("Lyrics-Only Mode (No Background)", self)
        self._tray_transparent_act.setCheckable(True)
        self._tray_transparent_act.setChecked(self._theme_config.lyrics_only_transparent)
        self._tray_transparent_act.toggled.connect(self.set_lyrics_only_transparent)
        self._tray_menu.addAction(self._tray_transparent_act)

        self._tray_pin_act = QAction("Always on Top", self)
        self._tray_pin_act.setCheckable(True)
        self._tray_pin_act.toggled.connect(self.set_always_on_top)
        self._tray_menu.addAction(self._tray_pin_act)

        ct_label = (
            f"Click-Through (Ghost Mode) ({self._clickthrough_hotkey_pretty})"
            if self._clickthrough_hotkey_pretty
            else "Click-Through (Ghost Mode)"
        )
        self._tray_clickthrough_act = QAction(ct_label, self)
        self._tray_clickthrough_act.setCheckable(True)
        self._tray_clickthrough_act.toggled.connect(self.set_click_through)
        self._tray_menu.addAction(self._tray_clickthrough_act)

        self._tray_menu.addSeparator()

        self._tray_src_menu = self._tray_menu.addMenu("Audio Source")
        self._tray_src_group = QActionGroup(self)
        self._tray_src_group.setExclusive(True)

        self._tray_src_system = QAction("System Audio (WASAPI)", self)
        self._tray_src_system.setCheckable(True)
        self._tray_src_system.setChecked(True)
        self._tray_src_system.triggered.connect(lambda: self.set_audio_source(AudioSourceMode.SYSTEM))
        self._tray_src_group.addAction(self._tray_src_system)
        self._tray_src_menu.addAction(self._tray_src_system)

        self._tray_src_process = QAction(f"App ({self._target_process})", self)
        self._tray_src_process.setCheckable(True)
        self._tray_src_process.triggered.connect(lambda: self.set_audio_source(AudioSourceMode.PROCESS))
        self._tray_src_group.addAction(self._tray_src_process)
        self._tray_src_menu.addAction(self._tray_src_process)

        self._tray_menu.addSeparator()

        self._tray_updates_act = QAction("Check for Updates...", self)
        self._tray_updates_act.triggered.connect(self._check_updates_from_tray)
        self._tray_menu.addAction(self._tray_updates_act)

        self._tray_quit_act = QAction(f"Quit {APP_NAME}", self)
        self._tray_quit_act.triggered.connect(self.quit_application)
        self._tray_menu.addAction(self._tray_quit_act)

        self._tray.setContextMenu(self._tray_menu)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray.show()

    def _setup_hotkey(self) -> None:
        self._hotkey_bridge = GlobalHotkeyBridge(
            hotkey=self._hotkey_str,
            clickthrough_hotkey=self._clickthrough_hotkey_str,
            overlay_hotkey=self._overlay_hotkey_str,
            pause_hotkey=self._pause_hotkey_str,
            nudge_back_hotkey=self._nudge_back_hotkey_str,
            nudge_fwd_hotkey=self._nudge_fwd_hotkey_str,
            parent=self,
        )
        self._hotkey_bridge.triggered.connect(self.trigger_identify)
        self._hotkey_bridge.clickthrough_toggled.connect(self.toggle_click_through)
        self._hotkey_bridge.overlay_toggled.connect(self.toggle_overlay_mode)
        self._hotkey_bridge.pause_toggled.connect(self.toggle_pause_sync)
        self._hotkey_bridge.nudge_back_triggered.connect(lambda: self.nudge_sync(-0.5))
        self._hotkey_bridge.nudge_fwd_triggered.connect(lambda: self.nudge_sync(0.5))
        self._hotkey_bridge.error_occurred.connect(
            lambda msg: self._set_status("Hotkey unavailable")
        )
        self._hotkey_bridge.start()

    def _setup_media_observer(self) -> None:
        self._media_observer = WindowsMediaObserver(parent=self)
        self._media_observer.set_enabled(self._settings.auto_media_sync)
        self._media_observer.playback_playing_changed.connect(self._on_smtc_playback_changed)
        self._media_observer.media_track_changed.connect(self._on_smtc_track_changed)
        self._media_observer.media_seeked.connect(self._on_smtc_seeked)
        self._media_observer.start()

    def _setup_game_watcher(self) -> None:
        self._game_watcher = GameOverlayWatcher(parent=self)
        self._game_watcher.active_profile_changed.connect(self._on_active_game_profile_changed)
        self._game_watcher.foreground_app_changed.connect(self._on_foreground_app_changed)
        self._game_watcher.configure(
            self._settings.auto_game_overlay,
            self._settings.get_game_profiles(),
        )

    def _overlay_screen_rects(self) -> list[tuple[int, int, int, int]]:
        """Full monitor rects for Overlay Mode so borderless/fullscreen bottom edges aren't clipped."""
        return [
            (g.x(), g.y(), g.width(), g.height())
            for s in QApplication.screens()
            for g in [s.geometry()]
        ]

    def _move_overlay_to(self, x: int, y: int) -> tuple[int, int]:
        """Clamp ``(x, y)`` onto full monitor bounds and move the compact overlay there."""
        ox, oy, _, _ = clamp_rect_to_screens(x, y, 520, 128, self._overlay_screen_rects())
        self.move(ox, oy)
        return ox, oy

    def _restore_persisted_state(self) -> None:
        """Restore saved geometry (clamped to current screens), pin state, and audio source."""
        screens = [
            (g.x(), g.y(), g.width(), g.height())
            for s in QApplication.screens()
            for g in [s.availableGeometry()]
        ]
        if self._settings.normal_geometry:
            x, y, w, h = clamp_rect_to_screens(*self._settings.normal_geometry, screens)
            self.resize(w, h)
            self.move(x, y)
            self._pre_overlay_size = (w, h)

        self.set_audio_source(self._source_mode, persist=False)
        if self._settings.always_on_top:
            self.set_always_on_top(True, persist=False)

    def _save_window_geometry(self, from_drag: bool = False) -> None:
        if self._overlay_mode:
            self._save_overlay_position(auto_create=from_drag, show_feedback=from_drag)
            return
        if not self.isMaximized():
            self._settings.normal_geometry = [self.x(), self.y(), self.width(), self.height()]
            self._settings_store.save(self._settings)
            if hasattr(self, "_settings_panel"):
                self._settings_panel.sync_runtime_settings(self._settings, rebuild_profiles=False)
            if hasattr(self, "_settings_panel"):
                self._settings_panel.sync_runtime_settings(self._settings)

    # ------------------------------------------------------------------
    # Painting & Window Dragging
    # ------------------------------------------------------------------

    def _is_popup_menu_open(self) -> bool:
        return bool(
            (hasattr(self, "_source_menu") and self._source_menu.isVisible())
            or (hasattr(self, "_more_menu") and self._more_menu.isVisible())
        )

    def _is_transparent_lyrics_active(self) -> bool:
        """Return True when Lyrics-Only Transparent Mode should hide the card background."""
        if not self._theme_config.lyrics_only_transparent:
            return False
        if self._overlay_mode:
            return True
        if hasattr(self, "_content_stack"):
            return self._content_stack.currentIndex() == self._VIEW_LYRICS
        return True

    def _sync_hover_after_menu(self) -> None:
        QTimer.singleShot(
            15,
            lambda: self._update_transparent_chrome(
                hovered=self.rect().contains(self.mapFromGlobal(self.cursor().pos()))
            ),
        )

    def _update_transparent_chrome(self, hovered: Optional[bool] = None) -> None:
        """Show/hide window chrome for Transparent Mode and reclaim space on sub-panels."""
        if hovered is not None:
            self._window_hovered = bool(hovered)

        on_lyrics_view = (
            not hasattr(self, "_content_stack")
            or self._content_stack.currentIndex() == self._VIEW_LYRICS
        )
        transparent_active = self._is_transparent_lyrics_active()
        show_chrome = (not transparent_active) or (
            (self._window_hovered or self._is_popup_menu_open()) and not self._click_through
        )

        changed = False
        # Overlay top bar & main title bar follow transparent hover rules
        for widget_name in ("_ov_top_bar", "_title_bar"):
            widget = getattr(self, widget_name, None)
            if widget is not None and widget.isVisible() != show_chrome:
                widget.setVisible(show_chrome)
                changed = True

        # Now-Playing Card & Playback Dock collapse completely on Settings/History/Search
        # to give sub-panels ~40% more vertical breathing room, while retaining size on Lyrics
        # so hovering in Transparent Mode never shifts the lyrics vertically.
        show_playback_chrome = on_lyrics_view and show_chrome
        for widget_name in ("_np_card", "_footer_dock"):
            widget = getattr(self, widget_name, None)
            if widget is None:
                continue
            sp = widget.sizePolicy()
            want_retain = on_lyrics_view
            if sp.retainSizeWhenHidden() != want_retain:
                sp.setRetainSizeWhenHidden(want_retain)
                widget.setSizePolicy(sp)
                changed = True
            if widget.isVisible() != show_playback_chrome:
                widget.setVisible(show_playback_chrome)
                changed = True

        self._update_overlay_hover_controls(hovered=self._window_hovered)
        if changed or transparent_active:
            self.update()

    def paintEvent(self, _event) -> None:
        transparent_active = self._is_transparent_lyrics_active()
        if transparent_active:
            show_hover_chrome = (
                (self._window_hovered or self._is_popup_menu_open()) and not self._click_through
            )
            if not show_hover_chrome:
                return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        is_max = self.isMaximized()
        rect = (
            QRectF(0.0, 0.0, float(self.width()), float(self.height()))
            if is_max
            else QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        )
        radius = 0.0 if is_max else (18.0 if self._overlay_mode else 22.0)

        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.setClipPath(path)

        base_r, base_g, base_b = self._theme_config.preset_obj.base_rgb
        if transparent_active:
            # Subtle dark glass reveal while hovering so controls & drag areas stay clear
            painter.fillPath(path, QColor(base_r, base_g, base_b, 150))
            if self._overlay_mode and not is_max and self._overlay_progress > 0.002:
                bar_h = 2.5
                bar_y = float(self.height()) - bar_h
                ar, ag, ab = hex_to_rgb(self._theme_config.accent_color)
                painter.fillRect(QRectF(0.0, bar_y, float(self.width()), bar_h), QColor(255, 255, 255, 22))
                fill_w = max(4.0, float(self.width()) * min(1.0, max(0.0, self._overlay_progress)))
                painter.fillRect(QRectF(0.0, bar_y, fill_w, bar_h), QColor(ar, ag, ab, 215))
            if not is_max:
                painter.setClipping(False)
                painter.setPen(QPen(QColor(255, 255, 255, 34), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(rect, radius, radius)
            return

        # Base dark translucent glass backdrop tinted by active theme & opacity
        opacity_ratio = self._theme_config.background_opacity / 100.0
        base_alpha = int(round((225 if self._overlay_mode else 255) * opacity_ratio))
        painter.fillPath(path, QColor(base_r, base_g, base_b, max(120, min(255, base_alpha))))

        # Dynamic ambient cover-art (or theme preset) gradient overlay
        lin = QLinearGradient(0, 0, self.width(), self.height())
        c1 = QColor(self._ambient_c1)
        c1.setAlpha(int(round((165 if self._overlay_mode else 195) * opacity_ratio)))
        c2 = QColor(self._ambient_c2)
        c2.setAlpha(int(round((135 if self._overlay_mode else 170) * opacity_ratio)))
        lin.setColorAt(0.0, c1)
        lin.setColorAt(0.55, QColor(base_r, base_g, base_b, int(round(145 * opacity_ratio))))
        lin.setColorAt(1.0, c2)
        painter.fillPath(path, QBrush(lin))

        # Subtle top-left radial glow for depth
        rad = QRadialGradient(self.width() * 0.22, self.height() * 0.14, max(self.width(), self.height()) * 0.65)
        glow = QColor(self._ambient_c1)
        glow.setAlpha(int(round(95 * opacity_ratio)))
        rad.setColorAt(0.0, glow)
        rad.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.fillPath(path, QBrush(rad))

        # Slim 2.5px song progress bar along the bottom edge of Compact Overlay Mode
        if self._overlay_mode and not is_max and self._overlay_progress > 0.002:
            bar_h = 2.5
            bar_y = float(self.height()) - bar_h
            ar, ag, ab = hex_to_rgb(self._theme_config.accent_color)
            painter.fillRect(QRectF(0.0, bar_y, float(self.width()), bar_h), QColor(255, 255, 255, 22))
            fill_w = max(4.0, float(self.width()) * min(1.0, max(0.0, self._overlay_progress)))
            painter.fillRect(QRectF(0.0, bar_y, fill_w, bar_h), QColor(ar, ag, ab, 215))

        # Crisp translucent rim border (omit when maximized so edges sit flush)
        if not is_max:
            painter.setClipping(False)
            ar, ag, ab = hex_to_rgb(self._theme_config.accent_color)
            border_color = QColor(ar, ag, ab, 105) if self._click_through else QColor(255, 255, 255, 30)
            painter.setPen(QPen(border_color, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect, radius, radius)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_win32_styles()
        self._update_maximized_margins()
        self._apply_responsive_layout()
        self._update_sync_timer_interval()

    def _apply_responsive_layout(self) -> None:
        """Apply enlarged typography and centered column ONLY when maximized (zero drag glitches)."""
        if not hasattr(self, "_full_body_layout"):
            return
        maximized_full = self.isMaximized() and not self._overlay_mode
        new_scale = compute_ui_scale(self.width(), self.height()) if maximized_full else 1.0

        if maximized_full:
            max_col = int(round(760 * new_scale))
            avail_w = max(0, self.width() - 32)
            side_pad = max(0, (avail_w - max_col) // 2) if avail_w > max_col + 40 else 0
        else:
            side_pad = 0

        if side_pad != self._content_side_pad:
            self._content_side_pad = side_pad
            self._full_body_layout.setContentsMargins(side_pad, 0, side_pad, 0)

        if abs(new_scale - self._ui_scale) >= 0.005:
            self._ui_scale = new_scale
            self._title_bar.setFixedHeight(int(round(32 * new_scale)))
            self._footer_dock.setFixedHeight(int(round(44 * new_scale)))
            cov_sz = int(round(56 * min(1.35, new_scale)))
            self._cover_label.setFixedSize(cov_sz, cov_sz)
            self._settings_panel.set_ui_scale(new_scale)
            self.apply_theme(self._theme_config, persist=False)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._update_sync_timer_interval()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.WindowStateChange:
            if hasattr(self, "_max_btn"):
                self._max_btn.set_icon_name("restore" if self.isMaximized() else "maximize")
            self._update_maximized_margins()
            self._update_sync_timer_interval()
            self._apply_responsive_layout()
            self.update()
        elif event.type() in (QEvent.Type.WindowDeactivate, QEvent.Type.Leave):
            self._clear_all_stale_hovers()
        super().changeEvent(event)

    def _update_sync_timer_interval(self) -> None:
        """Throttle lyric sync ticks to 1Hz while hidden/minimized to tray; snap to 40ms when visible."""
        if not hasattr(self, "_sync_timer"):
            return
        visible_active = self.isVisible() and not self.isMinimized()
        target_ms = 40 if visible_active else 1000
        if self._sync_timer.interval() != target_ms:
            self._sync_timer.setInterval(target_ms)
            if visible_active and self._sync_timer.isActive() and not self._is_paused:
                self._on_sync_tick()

    def enterEvent(self, event) -> None:
        self._update_transparent_chrome(hovered=True)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._clear_all_stale_hovers()
        still_inside = self.rect().contains(self.mapFromGlobal(self.cursor().pos()))
        if not self._is_popup_menu_open() and not still_inside:
            self._update_transparent_chrome(hovered=False)
        super().leaveEvent(event)

    def _update_overlay_hover_controls(self, hovered: bool) -> None:
        """Show compact -0.5s/+0.5s nudge pills ONLY while hovering the Overlay window."""
        if not hasattr(self, "_ov_nudge_widget"):
            return
        should_show = (
            bool(hovered)
            and self._overlay_mode
            and not self._click_through
            and self._current_track is not None
        )
        if self._ov_nudge_widget.isVisible() != should_show:
            self._ov_nudge_widget.setVisible(should_show)

    def _clear_all_stale_hovers(self, except_widget: Optional[QWidget] = None) -> None:
        """Ensure no button retains a stuck hover highlight when transitioning to non-client areas."""
        for btn in self._icon_buttons:
            if btn is not except_widget:
                btn.clear_hover()

        prev = self._hovered_client_widget
        if prev is not None and prev is not except_widget:
            try:
                prev.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
                QApplication.sendEvent(prev, QEvent(QEvent.Type.Leave))
                prev.update()
            except RuntimeError:
                pass
            self._hovered_client_widget = None

    def _update_maximized_margins(self) -> None:
        """Keep maximized UI inside the monitor work area without shrinking WM_NCCALCSIZE."""
        if not hasattr(self, "_outer_layout"):
            return
        if self.isMaximized() and sys.platform == "win32":
            dpr = float(self.devicePixelRatioF() or 1.0)
            fx, fy = get_maximized_frame_padding_px(int(self.winId()))
            pad_x = int(round(fx / dpr))
            pad_y = int(round(fy / dpr))
            self._outer_layout.setContentsMargins(16 + pad_x, 12 + pad_y, 16 + pad_x, 16 + pad_y)
        else:
            self._outer_layout.setContentsMargins(16, 12, 16, 16)

    def nativeEvent(self, eventType, message):
        if sys.platform != "win32":
            return super().nativeEvent(eventType, message)

        try:
            if bytes(eventType) != b"windows_generic_MSG":
                return super().nativeEvent(eventType, message)

            msg = wintypes.MSG.from_address(int(message))
            msg_id = int(msg.message)
            hwnd = int(msg.hWnd) if msg.hWnd else int(self.winId())

            if msg_id == WM_GETMINMAXINFO:
                dpr = float(self.devicePixelRatioF() or 1.0)
                min_w = int(round(self.minimumWidth() * dpr))
                min_h = int(round(self.minimumHeight() * dpr))
                max_w = int(round(self.maximumWidth() * dpr)) if self.maximumWidth() < 16777215 else 0
                max_h = int(round(self.maximumHeight() * dpr)) if self.maximumHeight() < 16777215 else 0
                if handle_get_minmax_info(hwnd, int(msg.lParam), min_w, min_h, max_w, max_h):
                    return True, 0

            if msg_id == WM_NCCALCSIZE:
                # Always keep clientRect == winRect so WA_TranslucentBackground
                # (WS_EX_LAYERED / UpdateLayeredWindow) expands cleanly when maximized.
                return True, 0

            if msg_id == WM_SETCURSOR:
                hit_test = ctypes.c_short(int(msg.lParam) & 0xFFFF).value
                if hit_test in (HTCAPTION, HTMAXBUTTON):
                    set_win32_cursor(IDC_ARROW)
                    return True, 1
                if hit_test == HTCLIENT:
                    local_pt = self.mapFromGlobal(self.cursor().pos())
                    child = self.childAt(local_pt)
                    shape = child.cursor().shape() if child is not None else Qt.CursorShape.ArrowCursor
                    if shape == Qt.CursorShape.PointingHandCursor:
                        set_win32_cursor(IDC_HAND)
                        return True, 1
                    if shape == Qt.CursorShape.IBeamCursor:
                        set_win32_cursor(IDC_IBEAM)
                        return True, 1
                    if shape == Qt.CursorShape.ArrowCursor:
                        set_win32_cursor(IDC_ARROW)
                        return True, 1
                return super().nativeEvent(eventType, message)

            if msg_id in (WM_NCMOUSELEAVE, WM_MOUSELEAVE):
                self._max_btn_pressed = False
                self._clear_all_stale_hovers()
                if (
                    self._window_hovered
                    and not self._is_popup_menu_open()
                    and not self.rect().contains(self.mapFromGlobal(self.cursor().pos()))
                ):
                    self._update_transparent_chrome(hovered=False)
                return super().nativeEvent(eventType, message)

            if msg_id == WM_NCMOUSEMOVE:
                track_nc_mouse_leave(hwnd)
                if not self._window_hovered and not self._click_through:
                    self._update_transparent_chrome(hovered=True)
                if int(msg.wParam) != HTMAXBUTTON:
                    self._clear_all_stale_hovers()
                return super().nativeEvent(eventType, message)

            if msg_id == WM_NCLBUTTONDOWN and int(msg.wParam) == HTMAXBUTTON:
                # Suppress legacy Win32 maximize button rendering; handle click on mouse-up
                self._max_btn_pressed = True
                return True, 0

            if msg_id == WM_EXITSIZEMOVE:
                if not self._overlay_mode and not self.isMaximized():
                    self._save_window_geometry(from_drag=False)
                return super().nativeEvent(eventType, message)

            if msg_id == WM_NCLBUTTONUP and int(msg.wParam) == HTMAXBUTTON:
                if self._max_btn_pressed:
                    self._max_btn_pressed = False
                    self._max_btn.clear_hover()
                    self.toggle_maximize()
                return True, 0

            if msg_id == WM_NCHITTEST:
                if self._click_through:
                    self._clear_all_stale_hovers()
                    return True, HTTRANSPARENT

                # Overlay mode stays compact and freely draggable via Qt mouse events (no Snap/resize)
                if self._overlay_mode:
                    return super().nativeEvent(eventType, message)

                rect = get_window_rect(hwnd)
                if rect is None:
                    return super().nativeEvent(eventType, message)

                left, top, right, bottom = rect
                x, y = extract_signed_lparam_xy(int(msg.lParam))
                dpr = float(self.devicePixelRatioF() or 1.0)

                # Convert physical screen coordinates into local logical Qt coordinates first
                local_pos = QPoint(int((x - left) / dpr), int((y - top) / dpr))

                # 1. Maximize button hit-test for Windows 11 Snap Layouts flyout
                if self._max_btn.isVisible():
                    max_top_left = self._max_btn.mapTo(self, QPoint(0, 0))
                    max_rect = QRect(max_top_left, self._max_btn.size())
                    if max_rect.contains(local_pos):
                        self._clear_all_stale_hovers(except_widget=self._max_btn)
                        self._max_btn.set_hovered(True)
                        track_nc_mouse_leave(hwnd)
                        return True, HTMAXBUTTON

                # 2. Interactive controls ALWAYS take priority over resize borders & caption
                #    so clicking Pause, Close, Spot, etc. NEVER shows the resize cursor.
                child = self.childAt(local_pos)
                if _is_interactive_widget(child, self):
                    if self._hovered_client_widget is not child:
                        self._clear_all_stale_hovers(except_widget=child)
                        self._hovered_client_widget = child
                    self._max_btn.clear_hover()
                    return super().nativeEvent(eventType, message)

                # Cursor is NOT over an interactive widget -> immediately clear any stuck button hover
                self._clear_all_stale_hovers()

                # 3. Slim outer edge & corner resizing (disabled while maximized)
                if not self.isMaximized():
                    border_px = max(5, int(round(DEFAULT_RESIZE_BORDER_DIP * dpr)))
                    resize_hit = compute_resize_hittest(x, y, left, top, right, bottom, border_px)
                    if resize_hit is not None:
                        track_nc_mouse_leave(hwnd)
                        return True, resize_hit

                # 4. Draggable title bar & top header area -> native HTCAPTION (Windows Snap)
                if self._is_in_caption_region(local_pos):
                    track_nc_mouse_leave(hwnd)
                    return True, HTCAPTION

        except Exception as exc:
            logger.debug("nativeEvent handling skipped: %s", exc)

        return super().nativeEvent(eventType, message)

    def _is_in_caption_region(self, local_pos: QPoint) -> bool:
        """Return True if ``local_pos`` lies in the draggable title bar / header area."""
        if self._title_bar.isVisible():
            tb_origin = self._title_bar.mapTo(self, QPoint(0, 0))
            tb_rect = QRect(tb_origin, self._title_bar.size())
            # Include top padding margin above the title bar as draggable caption
            expanded_tb = QRect(0, 0, self.width(), tb_rect.bottom() + 6)
            if expanded_tb.contains(local_pos):
                return True

        # Allow dragging from non-interactive gaps above the content stack
        content_origin = self._content_stack.mapTo(self, QPoint(0, 0))
        if local_pos.y() < content_origin.y():
            return True

        return False

    def toggle_maximize(self) -> None:
        if self._overlay_mode:
            return
        want_max = not self.isMaximized()
        if sys.platform == "win32" and show_window_maximize_toggle(int(self.winId()), want_max):
            return
        if want_max:
            self.showMaximized()
        else:
            self.showNormal()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self.isMaximized():
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            if self._overlay_mode and hasattr(self, "_game_watcher") and self._game_watcher is not None:
                self._game_watcher.set_drag_active(True)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Space:
            focused = QApplication.focusWidget()
            if not isinstance(focused, (QLineEdit, QPlainTextEdit)) and (
                focused is None or focused.objectName() != "HotkeyCaptureBtn"
            ):
                if self._current_track is not None:
                    self.toggle_pause_sync()
                    event.accept()
                    return
        super().keyPressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        was_dragging = self._drag_offset is not None
        self._drag_offset = None
        if hasattr(self, "_game_watcher") and self._game_watcher is not None:
            self._game_watcher.set_drag_active(False)
        if was_dragging:
            self._save_window_geometry(from_drag=True)
        super().mouseReleaseEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._quitting:
            self._shutdown_resources()
            event.accept()
        else:
            # Minimize to tray instead of killing the background listener
            event.ignore()
            self.minimize_to_tray()

    # ------------------------------------------------------------------
    # Window Mode Toggles (Pin, Overlay, Click-Through, Tray)
    # ------------------------------------------------------------------

    def set_always_on_top(self, enabled: bool, persist: bool = True) -> None:
        enabled = bool(enabled)
        if enabled == self._always_on_top:
            return
        self._always_on_top = enabled

        self._pin_btn.blockSignals(True)
        self._pin_btn.setChecked(enabled)
        self._pin_btn.blockSignals(False)

        self._tray_pin_act.blockSignals(True)
        self._tray_pin_act.setChecked(enabled)
        self._tray_pin_act.blockSignals(False)

        if persist and not self._overlay_mode:
            self._settings.always_on_top = enabled
            self._settings_store.save(self._settings)

        self._apply_window_flags()

    def set_overlay_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._overlay_mode:
            return
        self._overlay_mode = enabled

        self._overlay_btn.blockSignals(True)
        self._overlay_btn.setChecked(enabled)
        self._overlay_btn.blockSignals(False)

        self._tray_overlay_act.blockSignals(True)
        self._tray_overlay_act.setChecked(enabled)
        self._tray_overlay_act.blockSignals(False)

        if enabled:
            if self.isMaximized():
                self.showNormal()
            self._pre_overlay_size = (self.width(), self.height())
            self._pre_overlay_pos = self.pos()
            self._pre_overlay_pin = self._always_on_top
            self._settings.normal_geometry = [self.x(), self.y(), self.width(), self.height()]
            self._settings_store.save(self._settings)
            if hasattr(self, "_settings_panel"):
                self._settings_panel.sync_runtime_settings(self._settings, rebuild_profiles=False)

            self._full_page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
            self._overlay_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
            self._mode_stack.setCurrentIndex(1)
            self._mode_stack.updateGeometry()

            # Single rock-solid compact size: fits 2-line wrapped lyrics without ever resizing mid-song
            self.setFixedSize(520, 128)
            self.resize(520, 128)

            if not self._always_on_top:
                self.set_always_on_top(True, persist=False)
            else:
                self._sync_win32_styles()
            # Re-assert exact fixed overlay geometry after Win32 frame/style updates,
            # then move to the target coordinates so style/DPI transitions never nudge it.
            self.setFixedSize(520, 128)
            self.resize(520, 128)

            target_pos: Optional[tuple[int, int]] = None
            if self._active_game_profile is not None:
                target_pos = (
                    self._active_game_profile.overlay_x,
                    self._active_game_profile.overlay_y,
                )
                self._current_overlay_app_key = self._active_game_profile.process_name.lower()
            else:
                last_app = (
                    self._game_watcher.last_foreground_app
                    if hasattr(self, "_game_watcher") and self._game_watcher is not None
                    else None
                )
                matched_app = (
                    match_game_profile(
                        last_app[0],
                        self._settings.get_game_profiles(),
                        require_auto_activate=False,
                    )
                    if last_app is not None
                    else None
                )
                if matched_app is not None:
                    target_pos = (matched_app.overlay_x, matched_app.overlay_y)
                    self._current_overlay_app_key = matched_app.process_name.lower()
                elif self._settings.overlay_position:
                    target_pos = (
                        self._settings.overlay_position[0],
                        self._settings.overlay_position[1],
                    )
                    self._current_overlay_app_key = None

            if target_pos is not None:
                self._move_overlay_to(target_pos[0], target_pos[1])

            # Sync active/next lines (or current placeholder) and ensure timer & repaint are live
            if self._lyrics_widget.has_synced_lyrics or self._lyrics_widget.has_plain_lyrics:
                cur_line, nxt_line = self._lyrics_widget.get_overlay_lines()
                self._on_overlay_lines_changed(cur_line, nxt_line)
                if self._current_track is not None and not self._is_paused:
                    if not self._sync_timer.isActive():
                        self._sync_timer.start()
                    self._on_sync_tick()
            else:
                self._overlay_canvas.set_base_font_size(self._theme_config.lyric_font_size)
            QTimer.singleShot(50, self._refresh_overlay_repaint)
        else:
            if self._active_game_profile is not None:
                self._save_active_game_profile_position()
            else:
                self._save_overlay_position(auto_create=False, show_feedback=False)
            self._current_overlay_app_key = None
            if self._click_through:
                self.set_click_through(False)
            self._overlay_page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
            self._full_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
            self.setMinimumSize(420, 440)
            self.setMaximumSize(16777215, 16777215)
            self._mode_stack.setCurrentIndex(0)
            self._mode_stack.updateGeometry()
            self.resize(*self._pre_overlay_size)
            if self._pre_overlay_pos is not None:
                self.move(self._pre_overlay_pos)
            if not self._pre_overlay_pin and self._always_on_top:
                self.set_always_on_top(False, persist=False)
            self._sync_win32_styles()
            self._last_timer_text = ""
            self._lyrics_widget.force_recenter()

        self._update_transparent_chrome(hovered=self.underMouse())
        self.update()

    def toggle_overlay_mode(self) -> None:
        """Toggle Compact 2-line Overlay Mode on/off (optional global hotkey)."""
        self.set_overlay_mode(not self._overlay_mode)

    def _save_overlay_position(
        self,
        auto_create: bool = False,
        show_feedback: bool = False,
    ) -> None:
        """Persist the compact overlay's current ``(x, y)`` for the focused game/app and global fallback."""
        if not self._overlay_mode:
            return
        x, y = int(self.x()), int(self.y())

        # Case 1: an auto-activated game profile is currently focused
        if self._active_game_profile is not None:
            changed = (
                self._active_game_profile.overlay_x != x
                or self._active_game_profile.overlay_y != y
            )
            if not changed:
                return
            self._active_game_profile.overlay_x = x
            self._active_game_profile.overlay_y = y
            profiles = self._settings.get_game_profiles()
            for p in profiles:
                if p.process_name.lower() == self._active_game_profile.process_name.lower():
                    p.overlay_x = x
                    p.overlay_y = y
                    break
            self._settings.set_game_profiles(profiles)
            self._settings_store.save(self._settings)
            if hasattr(self, "_settings_panel"):
                self._settings_panel.sync_runtime_settings(self._settings)
            if hasattr(self, "_game_watcher") and self._game_watcher is not None:
                self._game_watcher.update_profiles(self._settings.get_game_profiles())
            if show_feedback:
                self._set_status(f"Saved position for {self._active_game_profile.label} ({x}, {y})")
            logger.info(
                "Saved game profile position: %s (%s) -> (%d, %d)",
                self._active_game_profile.label,
                self._active_game_profile.process_name,
                x,
                y,
            )
            return

        # Case 2: normal Overlay Mode — always update global fallback, and auto-remember per focused app
        self._settings.overlay_position = [x, y]
        saved_label: Optional[str] = None
        last_app = (
            self._game_watcher.last_foreground_app
            if hasattr(self, "_game_watcher") and self._game_watcher is not None
            else None
        )
        if last_app is not None and last_app[0]:
            proc_name, win_title = last_app
            profiles = self._settings.get_game_profiles()
            existing = match_game_profile(proc_name, profiles, require_auto_activate=False)
            if existing is not None:
                if existing.overlay_x != x or existing.overlay_y != y:
                    existing.overlay_x = x
                    existing.overlay_y = y
                    self._settings.set_game_profiles(profiles)
                    saved_label = existing.label
                self._current_overlay_app_key = existing.process_name.lower()
            elif auto_create:
                disp = derive_app_display_name(proc_name, win_title)
                new_prof = GameOverlayProfile(
                    process_name=proc_name,
                    display_name=disp,
                    overlay_x=x,
                    overlay_y=y,
                    click_through=self._click_through,
                    enabled=True,
                    auto_activate=False,
                )
                profiles.append(new_prof)
                self._settings.set_game_profiles(profiles)
                self._current_overlay_app_key = new_prof.process_name.lower()
                saved_label = new_prof.label
                logger.info(
                    "Auto-saved overlay position for %s (%s) -> (%d, %d)",
                    new_prof.label,
                    new_prof.process_name,
                    x,
                    y,
                )

        self._settings_store.save(self._settings)
        if hasattr(self, "_settings_panel"):
            self._settings_panel.sync_runtime_settings(self._settings)
        if hasattr(self, "_game_watcher") and self._game_watcher is not None:
            self._game_watcher.update_profiles(self._settings.get_game_profiles())
        if show_feedback and saved_label:
            self._set_status(f"Saved position for {saved_label} ({x}, {y})")

    def _save_active_game_profile_position(self) -> None:
        """Persist the overlay's current (x, y) into the currently focused game's profile."""
        if not self._overlay_mode or self._active_game_profile is None:
            return
        self._save_overlay_position(auto_create=False, show_feedback=False)

    def _on_foreground_app_changed(self, proc_name: str, _win_title: str) -> None:
        """Automatically move the Compact Overlay to a focused app's saved position when active."""
        if (
            self._quitting
            or self._demo_mode
            or not self._overlay_mode
            or self._active_game_profile is not None
            or self._drag_offset is not None
        ):
            return
        matched = match_game_profile(
            proc_name,
            self._settings.get_game_profiles(),
            require_auto_activate=False,
        )
        if matched is None:
            self._current_overlay_app_key = None
            return
        if self._current_overlay_app_key == matched.process_name.lower():
            return
        self._current_overlay_app_key = matched.process_name.lower()
        ox, oy = self._move_overlay_to(matched.overlay_x, matched.overlay_y)
        logger.info(
            "Overlay repositioned for %s (%s) -> (%d, %d)",
            matched.label,
            matched.process_name,
            ox,
            oy,
        )

    def _on_active_game_profile_changed(self, profile: Optional[GameOverlayProfile]) -> None:
        """Auto-activate/reposition Compact Overlay when a profiled game gains or loses focus."""
        if self._quitting or self._demo_mode:
            return
        if profile is not None:
            if (
                self._active_game_profile is not None
                and self._active_game_profile.process_name.lower() != profile.process_name.lower()
            ):
                # Save where the user left the overlay in the previous game before switching
                self._save_active_game_profile_position()

            if self._active_game_profile is None:
                self._pre_game_overlay_mode = self._overlay_mode
                self._pre_game_was_hidden = (not self.isVisible()) or self.isMinimized()
                self._pre_game_click_through = self._click_through

            self._active_game_profile = profile
            self._current_overlay_app_key = profile.process_name.lower()
            if not self.isVisible() or self.isMinimized():
                # Reveal without stealing focus from fullscreen/borderless game
                self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
                self.showNormal()
                self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)

            if not self._overlay_mode:
                self.set_overlay_mode(True)

            gx, gy = self._move_overlay_to(profile.overlay_x, profile.overlay_y)
            self.set_click_through(profile.click_through)
            QTimer.singleShot(60, self._refresh_overlay_repaint)
            logger.info(
                "Game profile active: %s (%s) -> overlay (%d, %d) click_through=%s",
                profile.label,
                profile.process_name,
                gx,
                gy,
                profile.click_through,
            )
            self._set_status(f"Game profile: {profile.label}")
        elif self._active_game_profile is not None:
            # Always remember wherever the user left the overlay while this game was focused
            self._save_active_game_profile_position()
            prev_label = self._active_game_profile.label
            if self._click_through != self._pre_game_click_through:
                self.set_click_through(self._pre_game_click_through)
            if not self._pre_game_overlay_mode and self._overlay_mode:
                self.set_overlay_mode(False)
            self._active_game_profile = None
            self._current_overlay_app_key = None
            if self._pre_game_was_hidden:
                self.hide()
            elif self._overlay_mode and hasattr(self, "_game_watcher") and self._game_watcher is not None:
                last_app = self._game_watcher.last_foreground_app
                if last_app is not None and last_app[0]:
                    self._on_foreground_app_changed(last_app[0], last_app[1])
            logger.info("Game profile deactivated: %s", prev_label)

    def toggle_click_through(self) -> None:
        """Toggle Click-Through mode on/off (bound to global hotkey)."""
        self.set_click_through(not self._click_through)

    def set_click_through(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._click_through:
            return
        self._click_through = enabled

        self._ov_clickthrough_btn.blockSignals(True)
        self._ov_clickthrough_btn.setChecked(enabled)
        self._ov_clickthrough_btn.blockSignals(False)

        self._tray_clickthrough_act.blockSignals(True)
        self._tray_clickthrough_act.setChecked(enabled)
        self._tray_clickthrough_act.blockSignals(False)

        if enabled and not self._always_on_top:
            self.set_always_on_top(True)

        self._apply_window_flags()
        self._update_transparent_chrome(hovered=self.underMouse())
        if enabled:
            hint = f" ({self._clickthrough_hotkey_pretty} to disable)" if self._clickthrough_hotkey_pretty else ""
            self._set_status(f"Click-Through ON{hint}")
        else:
            self._set_status("Click-Through OFF")
        self.update()

    @staticmethod
    def _ensure_app_ico() -> Optional[str]:
        try:
            ico = generate_app_icon()
            return str(ico) if ico.exists() else None
        except Exception:
            return None

    def _sync_win32_styles(self) -> None:
        """Apply native Win32 Snap/resize, topmost, taskbar icon, and click-through styles."""
        hwnd = int(self.winId())
        apply_frameless_snap_style(hwnd, enable_snap_and_resize=not self._overlay_mode)
        set_topmost_style(hwnd, self._always_on_top)
        set_click_through_style(hwnd, self._click_through)
        if self._app_ico_path:
            destroy_hicons(self._win32_hicons)
            self._win32_hicons = apply_window_ico(hwnd, self._app_ico_path)

    def _apply_window_flags(self) -> None:
        if sys.platform == "win32" and self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            # Update topmost & click-through in-place via Win32 without recreating the HWND
            # (prevents DWM translucent backing-store stalls and flicker when toggling Overlay/Pin).
            self._sync_win32_styles()
            self._update_maximized_margins()
            self.update()
            return

        was_visible = self.isVisible()
        was_maximized = self.isMaximized()
        pos = self.pos()
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowSystemMenuHint
        )
        if self._always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        if self._click_through:
            flags |= Qt.WindowType.WindowTransparentForInput
        self.setWindowFlags(flags)
        if not was_maximized:
            self.move(pos)
        if was_visible:
            if was_maximized:
                self.showMaximized()
            else:
                self.show()
        self._sync_win32_styles()
        self._update_maximized_margins()

    def set_audio_source(self, mode: AudioSourceMode, persist: bool = True) -> None:
        if mode == AudioSourceMode.DISCORD:
            mode = AudioSourceMode.PROCESS
        self._source_mode = mode
        is_proc = mode == AudioSourceMode.PROCESS

        label = self._target_process if is_proc else "System"
        short_label = label[:-4] if label.lower().endswith(".exe") else label
        self._source_pill_btn.setText(f"{short_label}  ▾")
        self._tray_src_system.setChecked(not is_proc)
        self._tray_src_process.setChecked(is_proc)

        if persist:
            self._settings.audio_source = "process" if is_proc else "system"
            self._settings_store.save(self._settings)

        if is_proc and not self._proctap_ok:
            self._set_status("proc-tap unavailable (will use System)")
        else:
            self._set_status(f"Source: {label}" if is_proc else "Source: System Audio")

    def _on_target_process_changed(self, process_name: str) -> None:
        cleaned = (process_name or "").strip()
        if not cleaned:
            return
        self._target_process = cleaned
        self._tray_src_process.setText(f"App ({cleaned})")
        self._settings.target_process = cleaned
        self._settings_store.save(self._settings)
        if self._source_mode == AudioSourceMode.PROCESS:
            short_label = cleaned[:-4] if cleaned.lower().endswith(".exe") else cleaned
            self._source_pill_btn.setText(f"{short_label}  ▾")
            self._set_status(f"Source: {cleaned}")

    def set_auto_spot(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._settings.auto_spot = enabled
        self._settings_store.save(self._settings)
        self._tray_autospot_act.blockSignals(True)
        self._tray_autospot_act.setChecked(enabled)
        self._tray_autospot_act.blockSignals(False)
        self._settings_panel.set_settings(self._settings)
        self._set_status("Auto-Spot ON" if enabled else "Auto-Spot OFF")

    def apply_settings(self, settings: AppSettings) -> None:
        # Preserve live window/overlay coordinates so SettingsPanel can never clobber
        # positions saved since Settings was last synced.
        prev_normal = self._settings.normal_geometry
        prev_overlay = self._settings.overlay_position
        merged = settings.normalized()
        if prev_normal is not None:
            merged.normal_geometry = list(prev_normal)
        if prev_overlay is not None:
            merged.overlay_position = list(prev_overlay)
        self._settings = merged
        self._capture_duration = self._settings.capture_duration
        self._settings_store.save(self._settings)
        if hasattr(self, "_settings_panel"):
            self._settings_panel.sync_runtime_settings(self._settings, rebuild_profiles=False)
        self._lyrics_widget.set_romanization_mode(self._settings.romanization_mode)
        self._lyrics_widget.set_plain_auto_scroll(self._settings.plain_auto_scroll)
        if self._lyrics_widget.has_plain_lyrics:
            self._update_unsynced_badge_for_current_mode()
        if self._lyrics_widget.set_translation_target(self._settings.translation_target):
            self._start_live_translation(self._settings.translation_target)
        if self._overlay_mode and self._lyrics_widget.has_synced_lyrics:
            cur_line, nxt_line = self._lyrics_widget.get_overlay_lines()
            self._on_overlay_lines_changed(cur_line, nxt_line)
        self._tray_autospot_act.blockSignals(True)
        self._tray_autospot_act.setChecked(self._settings.auto_spot)
        self._tray_autospot_act.blockSignals(False)
        if hasattr(self, "_media_observer") and self._media_observer is not None:
            self._media_observer.set_enabled(self._settings.auto_media_sync)
        if hasattr(self, "_game_watcher") and self._game_watcher is not None:
            self._game_watcher.configure(
                self._settings.auto_game_overlay,
                self._settings.get_game_profiles(),
            )
        if not self._settings.auto_media_sync and not self._settings.auto_spot:
            self._smtc_skip_timer.stop()
            self._pending_skip_track = None
            self._pending_skip_app_id = None
            self._pending_skip_waiting_play = False

    def rebind_hotkeys(self, hotkeys: dict[str, str]) -> None:
        identify_hotkey = (hotkeys.get("identify") or "").strip() or self._hotkey_str
        clickthrough_hotkey = (hotkeys.get("clickthrough") or "").strip()
        self._hotkey_str = identify_hotkey
        self._hotkey_pretty = GlobalHotkeyBridge.human_readable(identify_hotkey)
        self._clickthrough_hotkey_str = clickthrough_hotkey or None
        self._clickthrough_hotkey_pretty = GlobalHotkeyBridge.human_readable(
            self._clickthrough_hotkey_str
        )
        self._overlay_hotkey_str = (hotkeys.get("overlay") or "").strip() or None
        self._pause_hotkey_str = (hotkeys.get("pause") or "").strip() or None
        self._nudge_back_hotkey_str = (hotkeys.get("nudge_back") or "").strip() or None
        self._nudge_fwd_hotkey_str = (hotkeys.get("nudge_fwd") or "").strip() or None

        self._identify_btn.setToolTip(f"Identify playing audio ({self._hotkey_pretty})")
        if self._current_track is None:
            self._track_artist_label.setText(f"Press {self._hotkey_pretty} or click Spot")
        self._tray.setToolTip(f"{APP_NAME} ({self._hotkey_pretty})")
        self._tray_identify_act.setText(f"Identify Song ({self._hotkey_pretty})")
        ct_label = (
            f"Click-Through (Ghost Mode) ({self._clickthrough_hotkey_pretty})"
            if self._clickthrough_hotkey_pretty
            else "Click-Through (Ghost Mode)"
        )
        self._tray_clickthrough_act.setText(ct_label)
        ct_hint = (
            f"Press {self._clickthrough_hotkey_pretty} or click System Tray icon to toggle off"
            if self._clickthrough_hotkey_pretty
            else "Click System Tray icon or tray menu to disable"
        )
        self._ov_clickthrough_btn.setToolTip(f"Click-Through Ghost Mode ({ct_hint})")

        if self._hotkey_bridge is not None:
            self._hotkey_bridge.stop()
        self._setup_hotkey()
        self._set_status(f"Hotkeys updated ({self._hotkey_pretty})")

    def minimize_to_tray(self) -> None:
        self.hide()

    def restore_and_focus(self) -> None:
        if self._click_through:
            # Always restore interactivity when focusing from toast or tray
            self.set_click_through(False)
        if self.isMaximized():
            self.showMaximized()
        else:
            self.showNormal()
        self.raise_()
        self.activateWindow()
        self._lyrics_widget.force_recenter()

    def toggle_visibility(self) -> None:
        if self._click_through:
            self.restore_and_focus()
            return
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.restore_and_focus()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self._click_through:
                self.restore_and_focus()
                self._set_status("Click-Through disabled")
                return
            self.toggle_visibility()

    def quit_application(self) -> None:
        self._quitting = True
        self._shutdown_resources()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _shutdown_resources(self) -> None:
        if self._theme_save_timer.isActive():
            self._theme_save_timer.stop()
            self._flush_theme_save()
        self._save_window_geometry()
        self._sync_timer.stop()
        self._color_anim_timer.stop()
        self._smtc_skip_timer.stop()
        if hasattr(self, "_media_observer") and self._media_observer is not None:
            self._media_observer.stop()
        if hasattr(self, "_game_watcher") and self._game_watcher is not None:
            self._game_watcher.stop()
        if self._hotkey_bridge is not None:
            self._hotkey_bridge.stop()
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_cancel()
            self._worker.wait(1500)
        if self._smtc_resolve_worker is not None and self._smtc_resolve_worker.isRunning():
            self._smtc_resolve_worker.request_cancel()
            self._smtc_resolve_worker.wait(1500)
        if self._history_worker is not None and self._history_worker.isRunning():
            self._history_worker.wait(1500)
        if self._translate_worker is not None and self._translate_worker.isRunning():
            self._translate_worker.wait(1000)
        if self._upgrade_worker is not None and self._upgrade_worker.isRunning():
            self._upgrade_worker.request_cancel()
            self._upgrade_worker.wait(1000)
        if hasattr(self, "_lyrics_picker_panel"):
            self._lyrics_picker_panel.shutdown()
        if hasattr(self, "_settings_panel"):
            self._settings_panel.shutdown()
        if hasattr(self, "_toast_banner") and self._toast_banner is not None:
            self._toast_banner.hide()
            self._toast_banner.close()
        if self._tray is not None:
            self._tray.hide()
        try:
            from ..vocal_fallback import unload_whisper_models

            unload_whisper_models("shutdown")
        except Exception:
            pass
        try:
            unload_romanizer_caches("shutdown")
        except Exception:
            pass
        destroy_hicons(self._win32_hicons)
        self._win32_hicons = (0, 0)

    # ------------------------------------------------------------------
    # View Switching, Song History, Settings & Theme Customization
    # ------------------------------------------------------------------

    def set_active_view(self, view_index: int) -> None:
        if view_index == self._VIEW_THEME:
            self._settings_panel.select_tab(SettingsPanel.TAB_APPEARANCE)
            view_index = self._VIEW_SETTINGS
        valid = (
            self._VIEW_LYRICS,
            self._VIEW_HISTORY,
            self._VIEW_SETTINGS,
            self._VIEW_LYRICS_PICKER,
        )
        if view_index not in valid:
            view_index = self._VIEW_LYRICS
        self._content_stack.setCurrentIndex(view_index)
        self._history_btn.setChecked(view_index == self._VIEW_HISTORY)
        self._settings_btn.setChecked(view_index == self._VIEW_SETTINGS)
        if view_index == self._VIEW_HISTORY:
            self._refresh_history_panel()
        elif view_index == self._VIEW_LYRICS:
            self._lyrics_widget.force_recenter()
        self._update_transparent_chrome(hovered=self.underMouse())

    def open_lyrics_picker(self) -> None:
        query = ""
        if self._current_track is not None:
            if not self._lyrics_widget.has_synced_lyrics:
                base_title = strip_instrumental_marker(self._current_track.title)
                query = f"{self._current_track.artist} {base_title}".strip()
            else:
                query = self._current_track.display_name
        self.set_active_view(self._VIEW_LYRICS_PICKER)
        self._lyrics_picker_panel.open_for_query(query)

    def _on_lyrics_candidate_selected(self, candidate: LyricsCandidate) -> None:
        # Check if user searched for a brand-new song (or no track is currently loaded)
        same_track = (
            self._current_track is not None
            and self._current_track.title.strip().lower() == candidate.title.strip().lower()
            and self._current_track.artist.strip().lower() == candidate.artist.strip().lower()
        )
        if not same_track:
            self._smtc_skip_timer.stop()
            self._bound_smtc_app_id = None
            self._bound_smtc_track = None
            self._smtc_intro_offset = None
            self._pending_skip_track = None
            self._pending_skip_app_id = None
            self._pending_skip_waiting_play = False
            track = TrackInfo(
                title=candidate.title,
                artist=candidate.artist,
                album=candidate.album,
                duration_sec=candidate.duration_sec,
                provider="Manual",
            )
            self._current_track = track
            self._capture_started_at = time.monotonic()
            self._user_nudge_sec = 0.0
            self._is_paused = False
            self._update_pause_button()
            self._update_track_header(track)
            self._update_offset_badge()
            self._set_sync_controls_enabled(True)
            self._timer_label.setText("0:00")
            self._cover_label.setPixmap(
                render_vector_icon("wave", color="#94A3B8", size=24).pixmap(24, 24)
            )
            self._cover_label.setText("")

            # Fetch cover art for the manually selected song in the background
            if self._history_worker is not None and self._history_worker.isRunning():
                self._history_worker.wait(500)
            art_worker = HistoryLyricsWorker(track, fetch_lyrics=False, parent=self)
            art_worker.cover_art_loaded.connect(self._on_cover_art_loaded)
            art_worker.finished.connect(lambda: setattr(self, "_history_worker", None))
            self._history_worker = art_worker
            art_worker.start()

            if candidate.result.is_synced and not self._sync_timer.isActive():
                self._sync_timer.start()
        elif candidate.duration_sec:
            self._current_track.duration_sec = candidate.duration_sec

        self._lyrics_widget.set_lyrics(candidate.result)
        self._update_unsynced_badge(candidate.result)
        if self._lyrics_widget.set_translation_target(self._settings.translation_target):
            self._start_live_translation(self._settings.translation_target)
        self._act_copy_lyrics.setEnabled(candidate.result.has_lyrics)
        self.set_active_view(self._VIEW_LYRICS)
        if same_track:
            self._set_status(f"Switched lyrics ({candidate.title})")
        elif candidate.result.is_synced:
            self._set_status("Loaded — click the current line to sync")
        else:
            self._set_status(f"Loaded plain lyrics ({candidate.title})")
        self._on_sync_tick()

    def _open_panel_from_tray(self, view_index: int) -> None:
        if self._overlay_mode:
            self.set_overlay_mode(False)
        self.restore_and_focus()
        self.set_active_view(view_index)

    def _check_updates_from_tray(self) -> None:
        self._open_panel_from_tray(self._VIEW_SETTINGS)
        self._settings_panel.select_tab(SettingsPanel.TAB_HOTKEYS)
        self._settings_panel.trigger_update_check()

    def _run_silent_startup_update_check(self) -> None:
        if not self._quitting and hasattr(self, "_settings_panel"):
            self._settings_panel.trigger_update_check(silent=True)

    def _on_update_available_badge(self, latest_version: str) -> None:
        has_upd = bool((latest_version or "").strip())
        if hasattr(self, "_settings_btn"):
            self._settings_btn.set_badge(has_upd)
            self._settings_btn.setToolTip(
                f"Settings & Theme — Update v{latest_version} available!"
                if has_upd
                else "Settings & Theme Customization"
            )

    def relaunch_application(self) -> None:
        """Restart LyricsLarper cleanly after an in-app update finishes."""
        import subprocess

        exe_path, pyw_script = get_launcher_paths()
        cmd = [str(exe_path), str(pyw_script)] if pyw_script is not None else [str(exe_path)]
        work_dir = str(pyw_script.parent if pyw_script is not None else exe_path.parent)
        self._quitting = True
        self._shutdown_resources()
        try:
            creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            subprocess.Popen(cmd, cwd=work_dir, creationflags=creation_flags)
        except Exception as exc:
            logger.warning("Failed to relaunch after update: %s", exc)
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _refresh_history_panel(self) -> None:
        entries = self._history_store.load()
        if (
            not entries
            and self._demo_mode
            and not self._demo_history_dismissed
            and self._current_track is not None
        ):
            entries = [
                HistoryEntry(
                    title=self._current_track.title,
                    artist=self._current_track.artist,
                    album=self._current_track.album,
                    cover_art_url=self._current_track.cover_art_url,
                    share_url=self._current_track.share_url,
                    identified_at="",
                    source="demo",
                )
            ]
        self._history_panel.set_entries(entries)

    def _on_history_entry_open_lyrics(self, entry: HistoryEntry) -> None:
        self._smtc_skip_timer.stop()
        self._bound_smtc_app_id = None
        self._bound_smtc_track = None
        self._smtc_intro_offset = None
        self._pending_skip_track = None
        self._pending_skip_app_id = None
        self._pending_skip_waiting_play = False
        track = entry.to_track_info()
        self._current_track = track
        self._capture_started_at = time.monotonic()
        self._user_nudge_sec = 0.0
        self._sync_timer.stop()

        self._update_track_header(track)
        self._update_offset_badge()
        self._set_sync_controls_enabled(True)
        self._timer_label.setText("0:00")
        self._lyrics_widget.show_message("Fetching lyrics...", track.display_name)
        self.set_active_view(self._VIEW_LYRICS)
        self._set_status("Loading lyrics from history...")

        if self._history_worker is not None and self._history_worker.isRunning():
            self._history_worker.wait(500)

        worker = HistoryLyricsWorker(
            track,
            translation_target=self._settings.translation_target,
            parent=self,
        )
        worker.cover_art_loaded.connect(self._on_cover_art_loaded)
        worker.lyrics_loaded.connect(self._on_history_lyrics_loaded)
        worker.finished.connect(lambda: setattr(self, "_history_worker", None))
        self._history_worker = worker
        worker.start()

    def _on_history_lyrics_loaded(self, result: LyricsResult) -> None:
        self._lyrics_widget.set_lyrics(result)
        self._act_copy_lyrics.setEnabled(result.has_lyrics)
        if result.is_synced:
            self._set_status("Loaded from history (click a line to sync)")
        elif result.has_lyrics:
            self._set_status("Loaded plain lyrics from history")
        else:
            self._set_status("No lyrics found for this track")

    def _on_history_delete(self, index: int) -> None:
        if self._demo_mode and not self._history_store.load():
            self._demo_history_dismissed = True
            self._history_panel.set_entries([])
            self._set_status("Removed from history")
            return
        entries = self._history_store.remove_at(index)
        self._history_panel.set_entries(entries)
        self._set_status("Removed from history")

    def _on_history_clear(self) -> None:
        self._demo_history_dismissed = True
        self._history_store.clear()
        self._history_panel.set_entries([])
        self._set_status("Song history cleared")

    def _start_live_translation(self, target_lang: str) -> None:
        lines = self._lyrics_widget.get_synced_line_texts()
        if not lines or target_lang == "off":
            return
        worker = TranslateLyricsWorker(lines, target_lang, parent=self)
        worker.translated_ready.connect(self._lyrics_widget.apply_translated_lines)
        worker.finished.connect(
            lambda w=worker: setattr(self, "_translate_worker", None)
            if self._translate_worker is w
            else None
        )
        self._translate_worker = worker
        worker.start()

    def _flush_theme_save(self) -> None:
        self._theme_store.save(self._theme_config)

    def set_lyrics_only_transparent(self, enabled: bool) -> None:
        """Quick toggle for Lyrics-Only Transparent Mode (used by System Tray menu)."""
        flag = bool(enabled)
        if flag == self._theme_config.lyrics_only_transparent:
            return
        updated = ThemeConfig.from_dict(self._theme_config.to_dict())
        updated.lyrics_only_transparent = flag
        self.apply_theme(updated, persist=True)
        self._set_status("Lyrics-Only Mode ON" if flag else "Lyrics-Only Mode OFF")

    def apply_theme(self, config: ThemeConfig, persist: bool = True) -> None:
        """Apply theme preset, accent color, opacity, cover tint, and lyric styling live."""
        cfg = config.normalized()
        self._theme_config = cfg
        if persist:
            self._theme_save_timer.start()

        full_qss = self._base_qss + "\n" + build_dynamic_theme_qss(cfg, ui_scale=self._ui_scale)
        if full_qss != self._last_applied_qss:
            self._last_applied_qss = full_qss
            self.setStyleSheet(full_qss)

        self._pulse.set_accent_color(cfg.accent_color)
        self._ov_pulse.set_accent_color(cfg.accent_color)
        for btn in self._icon_buttons:
            btn.set_accent_color(cfg.accent_color)

        lyric_style_key = (
            cfg.accent_color,
            cfg.lyric_font_size,
            cfg.lyric_font_family,
            cfg.lyric_text_color,
            cfg.lyrics_only_transparent,
            cfg.karaoke_sweep,
            cfg.karaoke_color,
            self._ui_scale,
        )
        if lyric_style_key != self._last_lyric_style_key:
            self._last_lyric_style_key = lyric_style_key
            self._lyrics_widget.set_theme_style(
                cfg.accent_color,
                cfg.lyric_font_size,
                font_family=cfg.lyric_font_family,
                text_color_hex=cfg.lyric_text_color,
                transparent_mode=cfg.lyrics_only_transparent,
                ui_scale=self._ui_scale,
                karaoke_sweep=cfg.karaoke_sweep,
                karaoke_color_hex=cfg.karaoke_color,
            )

        self._settings_panel.set_theme_config(cfg)
        if hasattr(self, "_tray_transparent_act"):
            self._tray_transparent_act.blockSignals(True)
            self._tray_transparent_act.setChecked(cfg.lyrics_only_transparent)
            self._tray_transparent_act.blockSignals(False)
        if hasattr(self, "_toast_banner") and self._toast_banner is not None:
            self._toast_banner.set_theme(cfg.accent_color, cfg.preset_obj.base_rgb)

        if cfg.dynamic_cover_tint and self._last_cover_colors is not None:
            c1, c2 = self._last_cover_colors
        else:
            preset = cfg.preset_obj
            c1 = QColor(*preset.primary_rgb)
            c2 = QColor(*preset.secondary_rgb)
        self._animate_ambient_to(c1, c2)
        self._overlay_canvas.set_base_font_size(cfg.lyric_font_size)
        self._overlay_canvas.set_font_family(cfg.lyric_font_family)
        self._overlay_canvas.set_text_color(cfg.lyric_text_color)
        self._overlay_canvas.set_accent_color(cfg.accent_color)
        self._overlay_canvas.set_karaoke_color(cfg.karaoke_color)
        self._overlay_canvas.set_transparent_mode(cfg.lyrics_only_transparent)
        self._overlay_canvas.set_karaoke_sweep(cfg.karaoke_sweep)
        if self._overlay_mode:
            if self._lyrics_widget.has_synced_lyrics:
                cur_line, nxt_line = self._lyrics_widget.get_overlay_lines()
                self._on_overlay_lines_changed(cur_line, nxt_line)
            else:
                self._overlay_canvas.update()
        self._update_transparent_chrome(hovered=self.underMouse())
        self.update()

    # ------------------------------------------------------------------
    # Identification Pipeline & Demo Mode
    # ------------------------------------------------------------------

    def _find_single_playing_smtc_music_session(self) -> Optional[SmtcSessionInfo]:
        """Return the active playing SMTC session if exactly one structured music player is playing.

        Requires ``album`` + ``artist`` + ``title`` + valid live timeline so regular YouTube
        videos or paused tabs never hijack Discord audio capture.
        """
        observer = getattr(self, "_media_observer", None)
        if observer is None or not self._settings.auto_media_sync:
            return None
        playing_music = [
            info
            for info in observer.get_sessions_snapshot()
            if (
                info.is_playing is True
                and bool(info.title)
                and bool(info.artist)
                and bool(info.album)
                and info.live_pos_sec is not None
                and info.end_sec > 0.0
            )
        ]
        return playing_music[0] if len(playing_music) == 1 else None

    def _start_smtc_resolve(self, session_info: SmtcSessionInfo) -> bool:
        """Launch ``SmtcResolveWorker`` under ``_identify_lock`` (0 Shazam calls)."""
        observer = getattr(self, "_media_observer", None)
        if observer is None or not self._identify_lock.acquire(blocking=False):
            return False
        self._smtc_fallback_pending = False
        self._set_listening_visuals(True)
        self._set_status(f"Syncing {session_info.title}...")
        resolver = SmtcResolveWorker(
            observer,
            session_info,
            translation_target=self._settings.translation_target,
            parent=self,
        )
        resolver.preview_ready.connect(self._on_smtc_preview_ready)
        resolver.resolved.connect(self._on_smtc_resolved)
        resolver.fallback_to_audio.connect(self._on_smtc_resolve_fallback)
        resolver.finished.connect(self._on_smtc_resolve_finished)
        self._smtc_resolve_worker = resolver
        resolver.start()
        return True

    def _maybe_auto_spot_initial_smtc(self) -> None:
        """If Auto-Spot + SMTC are both ON and music is already playing at launch, load it."""
        if (
            self._demo_mode
            or self._quitting
            or self._current_track is not None
            or not self._settings.auto_spot
            or not self._settings.auto_media_sync
            or self._source_mode != AudioSourceMode.SYSTEM
            or self._smtc_skip_timer.isActive()
        ):
            return
        session_info = self._find_single_playing_smtc_music_session()
        if session_info is not None:
            logger.info(
                "Auto-spotting already-playing SMTC music session [%s]: '%s' (%s)",
                session_info.app_id,
                session_info.title,
                session_info.artist,
            )
            self._start_smtc_resolve(session_info)

    def trigger_identify(self, _checked: bool = False, *, allow_smtc: bool = True) -> None:
        """Start a non-overlapping identification (instant SMTC if playing music, else audio capture)."""
        if (
            allow_smtc
            and self._source_mode == AudioSourceMode.SYSTEM
            and self._settings.auto_media_sync
        ):
            session_info = self._find_single_playing_smtc_music_session()
            if session_info is not None and self._start_smtc_resolve(session_info):
                return

        if not self._identify_lock.acquire(blocking=False):
            logger.debug("Identify request ignored: another identification is already running.")
            return

        self._set_listening_visuals(True)
        self._set_status("Starting capture...")

        worker = IdentifyWorker(
            source=self._source_mode,
            duration_sec=self._capture_duration,
            process_name=self._target_process,
            recognition_config=RecognitionConfig.from_settings(self._settings),
            translation_target=self._settings.translation_target,
            parent=self,
        )
        worker.stage_changed.connect(self._set_status)
        worker.level_changed.connect(self._level_bar.set_level)
        worker.download_progress.connect(self._on_model_download_progress)
        worker.track_identified.connect(self._on_track_identified)
        worker.cover_art_loaded.connect(self._on_cover_art_loaded)
        worker.toast_ready.connect(self._on_toast_ready)
        worker.lyrics_loaded.connect(self._on_lyrics_loaded)
        worker.failed.connect(self._on_identify_failed)
        worker.finished.connect(self._on_worker_finished)

        self._worker = worker
        worker.start()

    def cancel_identify(self) -> None:
        """Abort an in-progress audio capture or SMTC resolve cleanly."""
        self._smtc_skip_timer.stop()
        self._pending_skip_track = None
        self._pending_skip_app_id = None
        self._pending_skip_waiting_play = False
        self._smtc_fallback_pending = False
        if self._smtc_resolve_worker is not None and self._smtc_resolve_worker.isRunning():
            self._smtc_resolve_worker.request_cancel()
            self._set_status("Capture cancelled")
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_cancel()
            self._set_status("Capture cancelled")

    def _bind_smtc_session_for_track(
        self,
        track: TrackInfo,
        source_used: str,
        capture_started_at: float = 0.0,
    ) -> None:
        """Bind the currently playing SMTC session to ``track`` and anchor its intro offset."""
        self._bound_smtc_app_id = None
        self._bound_smtc_track = None
        self._smtc_intro_offset = None
        observer = getattr(self, "_media_observer", None)
        if observer is None or not self._settings.auto_media_sync:
            return
        sessions = observer.get_sessions_snapshot()
        if not sessions:
            return

        chosen: Optional[SmtcSessionInfo] = None
        # 1. Exact/fuzzy title match (prefer currently playing session)
        for playing_pref in (True, None, False):
            for info in sessions:
                if info.is_playing is playing_pref and smtc_matches_track(
                    info.title, info.artist, track
                ):
                    chosen = info
                    break
            if chosen is not None:
                break

        # 2. Fallback for System Audio: if a currently playing SMTC session matches the artist
        #    (e.g. YouTube album upload or differently titled version), bind to it.
        if chosen is None and source_used == "system":
            for info in sessions:
                if info.is_playing is True and smtc_artist_matches_track(
                    info.title, info.artist, track
                ):
                    chosen = info
                    break

        if chosen is None:
            return

        self._bound_smtc_app_id = chosen.app_id
        if chosen.app_id:
            self._last_music_smtc_app_id = chosen.app_id
        self._bound_smtc_track = (chosen.title, chosen.artist)

        now_mono = time.monotonic()
        smtc_pos = chosen.estimated_pos_now(now_mono)
        if smtc_pos is not None and capture_started_at > 0.0:
            song_time_now = max(0.0, track.match_offset + (now_mono - capture_started_at))
            intro_offset = song_time_now - smtc_pos
            # Snap tiny (<2.5s) audio/metadata jitter to 0.0 so studio tracks stay 1:1 with SMTC
            self._smtc_intro_offset = 0.0 if abs(intro_offset) <= 2.5 else round(intro_offset, 2)

        logger.info(
            "SMTC bound to session [%s]: '%s' (%s) [intro_offset=%s]",
            chosen.app_id,
            chosen.title,
            chosen.artist,
            f"{self._smtc_intro_offset:+.2f}s" if self._smtc_intro_offset is not None else "none",
        )

    def _on_track_identified(
        self,
        track: TrackInfo,
        capture_started_at: float,
        status_note: str,
        source_used: str = "system",
    ) -> None:
        self._smtc_skip_timer.stop()
        self._pending_skip_track = None
        self._pending_skip_app_id = None
        self._pending_skip_waiting_play = False
        self._current_track = track
        self._bind_smtc_session_for_track(track, source_used, capture_started_at=capture_started_at)
        self._capture_started_at = capture_started_at
        self._user_nudge_sec = self._nudge_store.get(track)
        self._is_paused = False
        self._update_pause_button()

        # Persist to song identification history log
        self._history_store.add(track, source=source_used)
        if self._content_stack.currentIndex() == self._VIEW_HISTORY:
            self._refresh_history_panel()

        self._update_track_header(track)
        self._update_offset_badge()
        self._set_sync_controls_enabled(True)
        self._lyrics_widget.show_message("Fetching lyrics...", track.display_name)
        self.set_active_view(self._VIEW_LYRICS)

        if status_note:
            self._set_status(status_note)
        elif track.provider:
            self._set_status(f"Found via {track.provider} — loading lyrics...")
        else:
            self._set_status("Track found — loading lyrics...")

        if not self._sync_timer.isActive():
            self._sync_timer.start()

    def _on_toast_ready(self, track: TrackInfo, art_bytes: bytes) -> None:
        # Never show toast banners while Compact Overlay Mode is already visible on top
        if self._overlay_mode and self.isVisible():
            return

        is_hidden = not self.isVisible() or self.isMinimized()
        is_covered = (
            self.isVisible()
            and not self.isMinimized()
            and not self.isActiveWindow()
            and not self._always_on_top
        )
        if not is_hidden and not is_covered:
            return

        def _show_in_app_banner() -> None:
            pix = (
                create_rounded_pixmap(art_bytes, size=54, radius=12)
                if art_bytes
                else render_app_badge_pixmap(54, listening=False, radius=12)
            )
            self._toast_banner.show_track(track, cover_pixmap=pix)

        # If Windows Focus Assist / Do Not Disturb is active (e.g., borderless game open)
        # or LyricsLarper is simply covered behind another app, show our non-focus-stealing banner.
        if is_windows_dnd_active() or is_covered:
            _show_in_app_banner()
            return

        ok = self._notifier.notify_track(
            track,
            tray_icon=self._tray,
            cover_art_bytes=art_bytes or None,
        )
        if not ok:
            _show_in_app_banner()

    def _on_cover_art_loaded(self, image_bytes: bytes) -> None:
        pix = create_rounded_pixmap(image_bytes, size=56, radius=14)
        if pix is not None:
            self._cover_label.setPixmap(pix)
            self._cover_label.setText("")

        c1, c2 = extract_ambient_colors(image_bytes)
        self._last_cover_colors = (c1, c2)
        if self._theme_config.dynamic_cover_tint:
            self._animate_ambient_to(c1, c2)

    def _update_unsynced_badge(self, result: Optional[LyricsResult]) -> None:
        if not hasattr(self, "_unsynced_badge_btn"):
            return
        if result is None or result.is_synced:
            self._unsynced_badge_btn.setVisible(False)
            return
        if result.instrumental:
            self._unsynced_badge_btn.setText("Instrumental ▾")
            self._unsynced_badge_btn.setToolTip(
                "Instrumental track — click to search for a vocal version"
            )
            self._unsynced_badge_btn.setVisible(True)
            return
        if result.has_lyrics:
            has_dur = bool(
                (self._current_track and self._current_track.duration_sec)
                or result.duration_sec
            )
            if self._settings.plain_auto_scroll and has_dur:
                self._unsynced_badge_btn.setText("Est. Sync ▾")
                self._unsynced_badge_btn.setToolTip(
                    "Unsynced lyrics with estimated auto-scroll — click to switch to a synced version"
                )
            else:
                self._unsynced_badge_btn.setText("Unsynced ▾")
                self._unsynced_badge_btn.setToolTip(
                    "No synced timestamps on LRCLIB — click to switch lyrics version"
                )
            self._unsynced_badge_btn.setVisible(True)
            return
        self._unsynced_badge_btn.setVisible(False)

    def _update_unsynced_badge_for_current_mode(self) -> None:
        if not hasattr(self, "_unsynced_badge_btn"):
            return
        if self._lyrics_widget.has_plain_lyrics:
            has_dur = bool(self._current_track and self._current_track.duration_sec)
            self._unsynced_badge_btn.setText(
                "Est. Sync ▾" if (self._settings.plain_auto_scroll and has_dur) else "Unsynced ▾"
            )
            self._unsynced_badge_btn.setVisible(True)

    def _start_synced_upgrade(self, track: TrackInfo) -> None:
        if self._quitting or self._demo_mode or is_instrumental_title(track.title):
            return
        if self._upgrade_worker is not None and self._upgrade_worker.isRunning():
            self._upgrade_worker.request_cancel()
        worker = SyncedUpgradeWorker(
            track,
            translation_target=self._settings.translation_target,
            parent=self,
        )
        worker.upgraded_ready.connect(self._on_lyrics_upgraded_to_synced)
        worker.finished.connect(
            lambda w=worker: setattr(self, "_upgrade_worker", None)
            if self._upgrade_worker is w
            else None
        )
        self._upgrade_worker = worker
        worker.start()

    def _on_lyrics_upgraded_to_synced(
        self,
        title: str,
        artist: str,
        upgraded: LyricsResult,
    ) -> None:
        if (
            self._quitting
            or self._current_track is None
            or self._lyrics_widget.has_synced_lyrics
            or not upgraded.is_synced
        ):
            return
        if (
            self._current_track.title.strip().lower() != title.strip().lower()
            or self._current_track.artist.strip().lower() != artist.strip().lower()
        ):
            return
        logger.info(
            "Background syncedlyrics upgrade succeeded for %s",
            self._current_track.display_name,
        )
        self._on_lyrics_loaded(upgraded, allow_bg_upgrade=False)

    def _on_lyrics_loaded(
        self,
        result: LyricsResult,
        allow_bg_upgrade: bool = True,
    ) -> None:
        self._lyrics_widget.set_lyrics(result)
        self._update_unsynced_badge(result)
        self._act_copy_lyrics.setEnabled(result.has_lyrics)
        provider = (self._current_track.provider or "").strip() if self._current_track else ""
        suffix = f" • {provider}" if provider else ""
        if result.is_synced:
            src = f"Synced • {result.source}{suffix}" if result.source else f"Synced{suffix}"
            self._set_status(src)
            self._on_sync_tick()
        elif result.instrumental:
            self._set_status(f"Instrumental{suffix}")
        elif result.has_lyrics:
            has_dur = bool(
                (self._current_track and self._current_track.duration_sec)
                or result.duration_sec
            )
            mode_tag = "Est. Sync" if (self._settings.plain_auto_scroll and has_dur) else "Plain"
            src = f"{mode_tag} • {result.source}{suffix}" if result.source else f"{mode_tag}{suffix}"
            self._set_status(src)
            if allow_bg_upgrade and self._current_track is not None:
                self._start_synced_upgrade(self._current_track)
        else:
            self._set_status(f"No lyrics{suffix}")

    def _on_identify_failed(self, title: str, detail: str) -> None:
        self._set_status(title)
        if self._current_track is None:
            is_no_match = "identify" in title.lower() or "rate" in title.lower()
            self._lyrics_widget.show_message(
                title,
                detail,
                show_search=is_no_match,
            )

    def _on_worker_finished(self) -> None:
        self._dl_progress_box.setVisible(False)
        self._set_listening_visuals(False)
        self._worker = None
        if self._identify_lock.locked():
            self._identify_lock.release()
        if hasattr(self, "_settings_panel"):
            self._settings_panel.sync_runtime_settings(self._settings)

    def _on_model_download_progress(self, frac: float, dl_mb: float, tot_mb: float) -> None:
        if frac < 0.0:
            self._dl_progress_box.setVisible(False)
            return
        pct = int(round(max(0.0, min(1.0, frac)) * 100))
        self._level_bar.setVisible(False)
        self._dl_progress_box.setVisible(True)
        self._dl_progress_bar.setValue(pct)
        model_name = self._settings.vocal_model_size
        if tot_mb > 0 and dl_mb > 0:
            self._dl_progress_lbl.setText(
                f"Downloading Vocal AI ({model_name})... {pct}% ({dl_mb:.0f} / {tot_mb:.0f} MB)"
            )
        else:
            self._dl_progress_lbl.setText(f"Downloading Vocal AI ({model_name})... {pct}%")

    def load_demo_track(self) -> None:
        """Load the built-in offline demo track, cover art, and timed lyrics."""
        track, lyrics, cover_bytes = build_demo_track()
        self._current_track = track
        self._capture_started_at = time.monotonic()
        self._user_nudge_sec = 0.0
        self._is_paused = False
        self._update_pause_button()

        self._update_track_header(track)
        self._on_cover_art_loaded(cover_bytes)
        self._lyrics_widget.set_lyrics(lyrics)
        self._act_copy_lyrics.setEnabled(lyrics.has_lyrics)
        self._update_offset_badge()
        self._set_sync_controls_enabled(True)
        self._set_status("Demo preview")

        if not self._sync_timer.isActive():
            self._sync_timer.start()
        self._on_sync_tick()

    # ------------------------------------------------------------------
    # Sync Clock, Play/Pause, SMTC, Auto-Spot, Nudges & Actions
    # ------------------------------------------------------------------

    def _current_playback_time(self) -> float:
        if self._current_track is None:
            return 0.0
        if self._is_paused:
            return self._paused_at_time
        return compute_playback_time(
            match_offset=self._current_track.match_offset,
            capture_started_at=self._capture_started_at,
            now=time.monotonic(),
            user_nudge_sec=self._user_nudge_sec,
        )

    def toggle_pause_sync(self) -> None:
        if self._current_track is None:
            return
        self.set_sync_paused(not self._is_paused)

    def set_sync_paused(self, paused: bool) -> None:
        if self._current_track is None or paused == self._is_paused:
            return
        if paused:
            self._paused_at_time = self._current_playback_time()
            self._is_paused = True
            self._sync_timer.stop()
            self._set_status("Lyrics paused")
        else:
            self._is_paused = False
            self._user_nudge_sec = round(
                compute_nudge_for_target_time(
                    target_time=self._paused_at_time,
                    match_offset=self._current_track.match_offset,
                    capture_started_at=self._capture_started_at,
                    now=time.monotonic(),
                ),
                2,
            )
            self._update_offset_badge()
            if not self._sync_timer.isActive():
                self._sync_timer.start()
            self._set_status("Lyrics resumed")
            self._on_sync_tick()
        self._update_pause_button()

    def _update_pause_button(self) -> None:
        if hasattr(self, "_play_pause_btn"):
            self._play_pause_btn.set_icon_name("play" if self._is_paused else "pause")

    def _smtc_matches_active_track(
        self,
        smtc_title: str,
        smtc_artist: str,
        app_id: str = "",
    ) -> bool:
        if self._current_track is not None and smtc_matches_track(
            smtc_title, smtc_artist, self._current_track
        ):
            return True
        if self._bound_smtc_track is not None:
            if (not app_id or not self._bound_smtc_app_id or app_id == self._bound_smtc_app_id) and (
                is_same_smtc_track(
                    smtc_title,
                    smtc_artist,
                    self._bound_smtc_track[0],
                    self._bound_smtc_track[1],
                )
            ):
                return True
        return False

    def _on_smtc_playback_changed(
        self,
        is_playing: bool,
        smtc_title: str = "",
        smtc_artist: str = "",
        app_id: str = "",
    ) -> None:
        if self._demo_mode or not self._settings.auto_media_sync:
            return

        # Handle play/pause on a track we just skipped to
        if self._pending_skip_track is not None and is_same_smtc_track(
            smtc_title, smtc_artist, self._pending_skip_track[0], self._pending_skip_track[1]
        ):
            if not is_playing:
                self._smtc_skip_timer.stop()
                self._smtc_fallback_pending = False
                if self._smtc_resolve_worker is not None and self._smtc_resolve_worker.isRunning():
                    self._smtc_resolve_worker.request_cancel()
                if self._worker is not None and self._worker.isRunning():
                    self._worker.request_cancel()
                self._pending_skip_waiting_play = True
                self._set_status("Track skipped (paused)")
            elif self._pending_skip_waiting_play:
                self._pending_skip_waiting_play = False
                self._set_status("Track skipped → spotting new song...")
                self._smtc_skip_timer.start(1200)
            return

        if self._current_track is None or (
            self._bound_smtc_app_id is None and self._is_paused
        ):
            # Auto-spot on Play when idle (or after an unbound track ended/paused)
            if (
                is_playing
                and self._settings.auto_spot
                and self._source_mode == AudioSourceMode.SYSTEM
                and not self._smtc_skip_timer.isActive()
                and self._worker is None
                and self._smtc_resolve_worker is None
            ):
                observer = getattr(self, "_media_observer", None)
                info = observer.get_session_by_id(app_id) if observer is not None else None
                is_known_music_app = bool(app_id) and app_id == getattr(
                    self, "_last_music_smtc_app_id", None
                )
                if (
                    info is not None
                    and info.title
                    and info.artist
                    and (bool(info.album) or is_known_music_app)
                    and info.live_pos_sec is not None
                    and info.end_sec > 0.0
                ):
                    self._pending_skip_track = (smtc_title, smtc_artist)
                    self._pending_skip_app_id = app_id
                    self._pending_skip_waiting_play = False
                    self._set_status("Playing detected → loading lyrics...")
                    logger.info(
                        "SMTC play auto-spot [%s]: '%s' (%s)",
                        app_id,
                        smtc_title,
                        smtc_artist,
                    )
                    self._smtc_skip_timer.start(700)
            if self._current_track is None:
                return
        # Ignore unrelated media sessions (e.g. pausing a separate video while listening to Discord)
        if not self._smtc_matches_active_track(smtc_title, smtc_artist, app_id):
            logger.info(
                "Ignored SMTC %s from unrelated media [%s]: '%s' (%s) (active: %s)",
                "play" if is_playing else "pause",
                app_id,
                smtc_title,
                smtc_artist,
                self._current_track.display_name,
            )
            return
        logger.info(
            "SMTC playback %s for %s",
            "resumed" if is_playing else "paused",
            self._current_track.display_name,
        )
        self.set_sync_paused(not is_playing)

    def _on_smtc_track_changed(
        self,
        new_title: str,
        new_artist: str,
        prev_title: str = "",
        prev_artist: str = "",
        is_playing: bool = True,
        app_id: str = "",
    ) -> None:
        if self._demo_mode:
            return
        if not self._settings.auto_media_sync and not self._settings.auto_spot:
            return

        # Verify this track change belongs to the active song's media player (or a chained rapid skip)
        # so switching an unrelated background video never hijacks active lyrics.
        matched_pending = self._pending_skip_track is not None and (
            is_same_smtc_track(
                prev_title, prev_artist, self._pending_skip_track[0], self._pending_skip_track[1]
            )
            or (bool(app_id) and app_id == self._pending_skip_app_id)
        )
        matched_current = self._current_track is not None and (
            self._smtc_matches_active_track(prev_title, prev_artist, app_id)
            or (bool(app_id) and app_id == self._bound_smtc_app_id)
        )

        # If the current track is NOT actively bound to any SMTC app (e.g. a previous Shazam
        # fallback failed/mismatched), never permanently lock out the user's known music player
        # or a structured music track (title + artist + album + duration).
        matched_unbound_music = False
        if (
            self._current_track is not None
            and self._bound_smtc_app_id is None
            and self._source_mode == AudioSourceMode.SYSTEM
        ):
            if bool(app_id) and app_id == getattr(self, "_last_music_smtc_app_id", None):
                matched_unbound_music = True
            elif is_playing and new_title and new_artist:
                observer = getattr(self, "_media_observer", None)
                info = observer.get_session_by_id(app_id) if observer is not None else None
                if info is not None and bool(info.album) and info.end_sec > 0.0:
                    matched_unbound_music = True

        # Ignore redundant notifications for the currently loaded song unless returning from a skip
        if (
            not matched_pending
            and self._current_track is not None
            and self._smtc_matches_active_track(new_title, new_artist, app_id)
        ):
            return

        if self._current_track is not None or self._pending_skip_track is not None:
            if not matched_pending and not matched_current and not matched_unbound_music:
                logger.info(
                    "Ignored SMTC track skip from unrelated media [%s]: '%s' (%s) -> '%s' (%s)",
                    app_id,
                    prev_title,
                    prev_artist,
                    new_title,
                    new_artist,
                )
                return
        elif not self._settings.auto_spot:
            return

        self._pending_skip_track = (new_title, new_artist)
        self._pending_skip_app_id = app_id or self._bound_smtc_app_id
        self._smtc_skip_retry_count = 0

        # Abort any in-flight capture or SMTC resolve of a skipped-past track
        self._smtc_fallback_pending = False
        if self._smtc_resolve_worker is not None and self._smtc_resolve_worker.isRunning():
            self._smtc_resolve_worker.request_cancel()
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_cancel()

        # Pause stale lyrics from the previous song while waiting to identify the new one
        if self._current_track is not None and not self._is_paused:
            self.set_sync_paused(True)

        if not is_playing:
            self._smtc_skip_timer.stop()
            self._pending_skip_waiting_play = True
            self._set_status("Track skipped (paused)")
            logger.info(
                "SMTC track skipped while paused [%s]: '%s' (%s) -> '%s' (%s) (waiting for play)",
                app_id,
                prev_title,
                prev_artist,
                new_title,
                new_artist,
            )
            return

        self._pending_skip_waiting_play = False
        self._set_status("Track skipped → loading new song...")
        logger.info(
            "SMTC track skipped [%s]: '%s' (%s) -> '%s' (%s) (auto-resolving in 0.55s)",
            app_id,
            prev_title,
            prev_artist,
            new_title,
            new_artist,
        )
        # Debounce rapid consecutive skips (A -> B -> C) & let the player update its timeline
        self._smtc_skip_timer.start(550)

    def _execute_smtc_skip_identify(self) -> None:
        if self._demo_mode or self._quitting:
            return
        if not self._settings.auto_media_sync and not self._settings.auto_spot:
            self._pending_skip_track = None
            self._pending_skip_app_id = None
            return
        worker_busy = (self._worker is not None and self._worker.isRunning()) or (
            self._smtc_resolve_worker is not None and self._smtc_resolve_worker.isRunning()
        )
        if worker_busy:
            if self._smtc_skip_retry_count < 12:
                self._smtc_skip_retry_count += 1
                self._smtc_skip_timer.start(250)
            return
        self._smtc_skip_retry_count = 0
        self._auto_spot_cooldown_until = time.monotonic() + 8.0

        # Try zero-Shazam direct SMTC resolution first when we have a live session snapshot
        observer = getattr(self, "_media_observer", None)
        session_info: Optional[SmtcSessionInfo] = None
        if observer is not None and self._pending_skip_app_id:
            session_info = observer.get_session_by_id(self._pending_skip_app_id)
        if (
            session_info is not None
            and session_info.title
            and session_info.live_pos_sec is not None
            and self._start_smtc_resolve(session_info)
        ):
            return

        self.trigger_identify(allow_smtc=False)

    def _on_smtc_preview_ready(self, track: TrackInfo, cover_bytes: bytes) -> None:
        """Show SMTC track title & cover art right away while fallback lyrics search finishes."""
        self._update_track_header(track)
        self.set_active_view(self._VIEW_LYRICS)
        self._lyrics_widget.show_message("Searching lyrics...", track.display_name)
        if cover_bytes:
            self._on_cover_art_loaded(cover_bytes)
        self._set_status(f"Searching lyrics • {track.title}...")

    def _on_smtc_resolved(
        self,
        track: TrackInfo,
        capture_started_at: float,
        lyrics: LyricsResult,
        cover_bytes: bytes,
        app_id: str,
        raw_title: str,
        raw_artist: str,
        is_playing: bool,
    ) -> None:
        self._smtc_skip_timer.stop()
        self._pending_skip_track = None
        self._pending_skip_app_id = None
        self._pending_skip_waiting_play = False
        self._drift_streak = 0
        self._drift_streak_sign = 0

        self._current_track = track
        self._capture_started_at = capture_started_at
        self._user_nudge_sec = self._nudge_store.get(track)
        self._bound_smtc_app_id = app_id
        if app_id:
            self._last_music_smtc_app_id = app_id
        self._bound_smtc_track = (raw_title, raw_artist)
        self._smtc_intro_offset = 0.0
        self._is_paused = False
        self._update_pause_button()

        self._history_store.add(track, source="smtc")
        if self._content_stack.currentIndex() == self._VIEW_HISTORY:
            self._refresh_history_panel()

        self._update_track_header(track)
        self._update_offset_badge()
        self._set_sync_controls_enabled(True)
        self.set_active_view(self._VIEW_LYRICS)

        if cover_bytes:
            self._on_cover_art_loaded(cover_bytes)
        self._on_lyrics_loaded(lyrics)
        self._on_toast_ready(track, cover_bytes)

        if is_playing:
            if not self._sync_timer.isActive():
                self._sync_timer.start()
            self._on_sync_tick()
        else:
            self.set_sync_paused(True)

    def _on_smtc_resolve_fallback(self, reason: str) -> None:
        logger.info("SMTC direct resolve skipped (%s) — falling back to audio capture", reason)
        self._smtc_fallback_pending = True

    def _on_smtc_resolve_finished(self) -> None:
        self._set_listening_visuals(False)
        self._smtc_resolve_worker = None
        if self._identify_lock.locked():
            self._identify_lock.release()
        if getattr(self, "_smtc_fallback_pending", False):
            self._smtc_fallback_pending = False
            if (
                not self._quitting
                and not self._smtc_skip_timer.isActive()
                and not self._pending_skip_waiting_play
            ):
                self.trigger_identify(allow_smtc=False)

    def _on_smtc_seeked(
        self,
        delta_sec: float,
        new_pos_sec: float,
        smtc_title: str = "",
        smtc_artist: str = "",
        app_id: str = "",
    ) -> None:
        if self._demo_mode or self._current_track is None or not self._settings.auto_media_sync:
            return
        if not self._smtc_matches_active_track(smtc_title, smtc_artist, app_id):
            logger.debug(
                "Ignored SMTC seek (%.1fs) from unrelated media [%s]: '%s' (%s) (active: %s)",
                delta_sec,
                app_id,
                smtc_title,
                smtc_artist,
                self._current_track.display_name,
            )
            return

        now = time.monotonic()
        # Use absolute SMTC position anchored by _smtc_intro_offset so repeated scrubs
        # NEVER accumulate drift (e.g. clicking 0:00 always lands cleanly on 0:00).
        if self._smtc_intro_offset is not None:
            target = max(0.0, float(new_pos_sec) + self._smtc_intro_offset)
        elif float(new_pos_sec) <= 1.2 and delta_sec < -1.0:
            target = 0.0
        elif self._is_paused:
            target = max(0.0, self._paused_at_time + delta_sec)
        else:
            target = max(0.0, self._current_playback_time() + delta_sec)

        if self._current_track.duration_sec:
            target = min(target, self._current_track.duration_sec)

        if self._is_paused:
            self._paused_at_time = max(0.0, target + self._user_nudge_sec)
            if self._status_label.text() == "Track ended":
                self.set_sync_paused(False)
            else:
                self._timer_label.setText(format_timestamp(self._paused_at_time))
                self._lyrics_widget.update_time(self._paused_at_time)
        else:
            # Keep un-nudged time anchored to `target` so the user's +/-0.5s nudge stays active
            self._capture_started_at = now + self._current_track.match_offset - target
            self._drift_streak = 0
            self._drift_streak_sign = 0
            self._on_sync_tick()

        logger.info(
            "Auto-synced SMTC seek (%+.1fs, pos=%.1fs) -> %s for %s",
            delta_sec,
            new_pos_sec,
            format_timestamp(target),
            self._current_track.display_name,
        )
        self._set_status(f"Synced seek → {format_timestamp(target)}")

    def _check_smtc_soft_drift(self, now_mono: float) -> None:
        """Silently correct 0.65s–2.0s browser buffering drift without touching user nudges."""
        if (
            self._demo_mode
            or self._is_paused
            or self._current_track is None
            or not self._settings.auto_media_sync
            or not self._bound_smtc_app_id
            or self._smtc_intro_offset is None
        ):
            return
        if now_mono - self._last_drift_check_mono < 1.0:
            return
        self._last_drift_check_mono = now_mono

        observer = getattr(self, "_media_observer", None)
        if observer is None:
            return
        info = observer.get_session_by_id(self._bound_smtc_app_id)
        if (
            info is None
            or info.is_playing is not True
            or not self._smtc_matches_active_track(info.title, info.artist, info.app_id)
        ):
            self._drift_streak = 0
            self._drift_streak_sign = 0
            return

        smtc_pos = info.estimated_pos_now(now_mono)
        if smtc_pos is None:
            return

        expected_base = max(0.0, smtc_pos + self._smtc_intro_offset)
        actual_base = max(0.0, self._current_track.match_offset + (now_mono - self._capture_started_at))
        drift = expected_base - actual_base

        if 0.65 <= abs(drift) < 2.0:
            sign = 1 if drift > 0 else -1
            if sign == self._drift_streak_sign:
                self._drift_streak += 1
            else:
                self._drift_streak = 1
                self._drift_streak_sign = sign
            if self._drift_streak >= 2:
                self._capture_started_at = now_mono + self._current_track.match_offset - expected_base
                self._drift_streak = 0
                self._drift_streak_sign = 0
                logger.info(
                    "SMTC soft-drift corrected (%+.2fs -> %s) for %s",
                    drift,
                    format_timestamp(expected_base),
                    self._current_track.display_name,
                )
        else:
            self._drift_streak = 0
            self._drift_streak_sign = 0

    def _on_sync_tick(self) -> None:
        if self._current_track is None or self._is_paused:
            return

        if not self._demo_mode:
            self._check_smtc_soft_drift(time.monotonic())

        current_time = self._current_playback_time()

        # In --demo mode, softly loop after the demo finishes so preview stays alive
        if self._demo_mode and self._current_track.duration_sec and current_time > self._current_track.duration_sec:
            self._capture_started_at = time.monotonic()
            self._user_nudge_sec = 0.0
            self._update_offset_badge()
            current_time = 0.0
        elif not self._demo_mode:
            end_limit = None
            if self._current_track.duration_sec:
                end_limit = self._current_track.duration_sec + 3.0
            else:
                last_line = self._lyrics_widget.get_last_line_time()
                if last_line is not None:
                    end_limit = last_line + 12.0

            if end_limit is not None and current_time > end_limit:
                self.set_sync_paused(True)
                self._set_status("Track ended")
                if (
                    self._settings.auto_spot
                    and not self._smtc_skip_timer.isActive()
                    and self._worker is None
                    and time.monotonic() >= self._auto_spot_cooldown_until
                ):
                    self._auto_spot_cooldown_until = time.monotonic() + 12.0
                    QTimer.singleShot(1200, self.trigger_identify)
                return

        if not self._overlay_mode:
            ts = format_timestamp(current_time)
            if ts != self._last_timer_text:
                self._last_timer_text = ts
                self._timer_label.setText(ts)
        if self._lyrics_widget.has_synced_lyrics:
            self._lyrics_widget.update_time(current_time)
            plain_changed = False
        else:
            plain_changed = self._lyrics_widget.update_plain_progress(
                current_time,
                self._current_track.duration_sec,
            )

        # Belt-and-suspenders: keep Overlay canvas locked to active lyrics & karaoke sweep
        overlay_text_changed = False
        overlay_sweep_changed = False
        if self._overlay_mode and self._lyrics_widget.has_synced_lyrics:
            cur_line, nxt_line = self._lyrics_widget.get_overlay_lines()
            overlay_text_changed = self._overlay_canvas.set_lines(cur_line, nxt_line)
            overlay_sweep_changed = self._overlay_canvas.set_karaoke_progress(
                self._lyrics_widget.active_line_progress
            )
        elif self._overlay_mode and plain_changed:
            cur_line, nxt_line = self._lyrics_widget.get_overlay_lines()
            overlay_text_changed = self._overlay_canvas.set_lines(cur_line, nxt_line)
            self._overlay_canvas.set_karaoke_progress(0.0)

        # Update slim bottom progress bar in Compact Overlay Mode (skip repaints when hidden)
        if self._overlay_mode:
            total_dur = self._current_track.duration_sec
            if not total_dur:
                last_ln = self._lyrics_widget.get_last_line_time()
                if last_ln and last_ln > 1.0:
                    total_dur = last_ln + 8.0
            if total_dur and total_dur > 0.0:
                self._overlay_progress = min(1.0, max(0.0, current_time / float(total_dur)))
            else:
                self._overlay_progress = 0.0
            px = int(round(self._overlay_progress * self.width()))
            progress_bar_visible = (not self._is_transparent_lyrics_active()) or (
                (self._window_hovered or self._is_popup_menu_open()) and not self._click_through
            )
            if overlay_text_changed:
                self._overlay_progress_px = px
                if self.isVisible():
                    self.repaint()
            elif overlay_sweep_changed or (progress_bar_visible and px != self._overlay_progress_px):
                self._overlay_progress_px = px
                self.update()

    def nudge_sync(self, delta_sec: float) -> None:
        if self._current_track is None:
            return
        if self._is_paused:
            self._paused_at_time = max(0.0, self._paused_at_time + delta_sec)
            self._timer_label.setText(format_timestamp(self._paused_at_time))
            self._lyrics_widget.update_time(self._paused_at_time)
            return
        self._user_nudge_sec = round(self._user_nudge_sec + delta_sec, 2)
        if not self._demo_mode:
            self._nudge_store.set(self._current_track, self._user_nudge_sec)
        self._update_offset_badge()
        self._on_sync_tick()

    def reset_sync_nudge(self) -> None:
        if self._current_track is None:
            return
        self._user_nudge_sec = 0.0
        if not self._demo_mode:
            self._nudge_store.set(self._current_track, 0.0)
        self._update_offset_badge()
        if not self._is_paused:
            self._on_sync_tick()

    def _on_lyric_line_clicked(self, target_time: float) -> None:
        if self._current_track is None:
            return
        if self._is_paused:
            self._paused_at_time = target_time
            self.set_sync_paused(False)
            return
        self._user_nudge_sec = round(
            compute_nudge_for_target_time(
                target_time=target_time,
                match_offset=self._current_track.match_offset,
                capture_started_at=self._capture_started_at,
                now=time.monotonic(),
            ),
            2,
        )
        self._update_offset_badge()
        self._on_sync_tick()

    def copy_current_track(self) -> None:
        if self._current_track is None:
            return
        try:
            pyperclip.copy(self._current_track.display_name)
            self._set_status("Track copied")
        except Exception as exc:
            logger.debug("Copy failed: %s", exc)

    def copy_current_lyrics(self) -> None:
        text = self._lyrics_widget.get_plain_text()
        if not text:
            return
        try:
            pyperclip.copy(text)
            self._set_status("Lyrics copied")
        except Exception as exc:
            logger.debug("Copy lyrics failed: %s", exc)

    def open_current_link(self) -> None:
        if self._current_track is None or not self._current_track.share_url:
            return
        try:
            webbrowser.open(self._current_track.share_url)
        except Exception as exc:
            logger.debug("Open link failed: %s", exc)

    def open_music_search(self, service: str) -> None:
        if self._current_track is None:
            return
        urls = build_music_search_urls(self._current_track)
        url = urls.get(service)
        if url:
            try:
                webbrowser.open(url)
            except Exception as exc:
                logger.debug("Open %s search failed: %s", service, exc)

    # ------------------------------------------------------------------
    # Visual Helpers
    # ------------------------------------------------------------------

    def _update_track_header(self, track: TrackInfo) -> None:
        self._track_title_label.setText(track.title or "Unknown Title")
        self._track_artist_label.setText(track.artist or "Unknown Artist")
        if track.album:
            self._track_album_label.setText(track.album)
            self._track_album_label.setVisible(True)
        else:
            self._track_album_label.setVisible(False)

        self._ov_track_label.setText(track.display_name)
        self._more_btn.setEnabled(True)
        self._act_copy_track.setEnabled(True)
        self._open_spotify_act.setEnabled(True)
        self._open_youtube_act.setEnabled(True)
        self._open_shazam_act.setEnabled(bool(track.share_url))
        low_url = (track.share_url or "").lower()
        if "spotify.com" in low_url:
            self._open_shazam_act.setText("Open on Spotify")
        elif "youtube.com" in low_url or "youtu.be" in low_url:
            self._open_shazam_act.setText("Open on YouTube")
        elif "genius.com" in low_url:
            self._open_shazam_act.setText("Open on Genius")
        elif "shazam.com" in low_url:
            self._open_shazam_act.setText("Open on Shazam")
        else:
            self._open_shazam_act.setText("Open Track Link")

    def _update_offset_badge(self) -> None:
        val = 0.0 if abs(self._user_nudge_sec) < 0.05 else self._user_nudge_sec
        sign = "+" if val > 0 else ""
        self._offset_badge_btn.setText(f"{sign}{val:.1f}s")

    def _set_sync_controls_enabled(self, enabled: bool) -> None:
        self._play_pause_btn.setEnabled(enabled)
        self._nudge_back_btn.setEnabled(enabled)
        self._nudge_fwd_btn.setEnabled(enabled)
        self._offset_badge_btn.setEnabled(enabled)

    def _set_listening_visuals(self, listening: bool) -> None:
        self._pulse.set_listening(listening)
        self._ov_pulse.set_listening(listening)
        self._lyrics_widget.set_message_icon(render_app_badge_pixmap(84, listening=listening, radius=20))
        self._identify_btn.setVisible(not listening)
        self._identify_btn.setEnabled(not listening)
        self._cancel_btn.setVisible(listening)
        self._level_bar.setVisible(listening)
        if not listening:
            self._level_bar.reset()
        self._tray_identify_act.setEnabled(not listening)

        icon = self._listening_icon if listening else self._idle_icon
        self._tray.setIcon(icon)
        self.setWindowIcon(icon)
        app = QApplication.instance()
        if app is not None:
            app.setWindowIcon(icon)

    def _set_status(self, text: str) -> None:
        self._status_label.setText(text)
        self._status_label.setToolTip(text)

    def _on_overlay_lines_changed(self, current_text: str, next_text: str) -> None:
        self._overlay_canvas.set_lines(current_text, next_text)
        if self._overlay_mode and self.isVisible():
            # Synchronous repaint forces Qt's WS_EX_LAYERED backing store to flush via UpdateLayeredWindow
            self.repaint()

    def _refresh_overlay_repaint(self) -> None:
        """Re-enforce fixed compact geometry and force a clean repaint after entering Overlay Mode."""
        if not self._overlay_mode:
            return
        if self.width() != 520 or self.height() != 128:
            self.setFixedSize(520, 128)
            self.resize(520, 128)
        self._overlay_canvas.set_base_font_size(self._theme_config.lyric_font_size)
        if self._lyrics_widget.has_synced_lyrics:
            cur_line, nxt_line = self._lyrics_widget.get_overlay_lines()
            self._overlay_canvas.set_lines(cur_line, nxt_line)
        self._overlay_canvas.update()
        self._overlay_page.update()
        if self.isVisible():
            self.repaint()

    def _animate_ambient_to(self, c1: QColor, c2: QColor) -> None:
        self._target_c1 = QColor(c1)
        self._target_c2 = QColor(c2)
        if not self._color_anim_timer.isActive():
            self._color_anim_timer.start()

    def _step_ambient_colors(self) -> None:
        done1, self._ambient_c1 = _lerp_color(self._ambient_c1, self._target_c1, 0.14)
        done2, self._ambient_c2 = _lerp_color(self._ambient_c2, self._target_c2, 0.14)
        self.update()
        if done1 and done2:
            self._color_anim_timer.stop()


def _lerp_color(cur: QColor, target: QColor, factor: float) -> tuple[bool, QColor]:
    dr = target.red() - cur.red()
    dg = target.green() - cur.green()
    db = target.blue() - cur.blue()
    if abs(dr) <= 1 and abs(dg) <= 1 and abs(db) <= 1:
        return True, QColor(target)
    return (
        False,
        QColor(
            int(cur.red() + dr * factor),
            int(cur.green() + dg * factor),
            int(cur.blue() + db * factor),
        ),
    )
