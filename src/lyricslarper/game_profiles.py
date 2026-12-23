"""Foreground game detection & per-game Compact Overlay profile management (Windows)."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from ctypes import wintypes
from typing import Optional, Sequence

import psutil
from PySide6.QtCore import QObject, QTimer, Signal

from .settings import GameOverlayProfile

logger = logging.getLogger(__name__)

_SHELL_PROCESS_BLOCKLIST = frozenset(
    {
        "explorer.exe",
        "searchhost.exe",
        "searchapp.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "applicationframehost.exe",
        "textinputhost.exe",
        "lockapp.exe",
        "dwm.exe",
        "systemsettings.exe",
        "taskmgr.exe",
        "nvidia overlay.exe",
        "gamebar.exe",
    }
)


def _norm_proc_name(name: str) -> str:
    cleaned = (name or "").strip().lower()
    if cleaned.endswith(".exe"):
        return cleaned[:-4]
    return cleaned


def match_game_profile(
    proc_name: Optional[str],
    profiles: Sequence[GameOverlayProfile],
) -> Optional[GameOverlayProfile]:
    """Return the first enabled :class:`GameOverlayProfile` matching ``proc_name`` (case-insensitive)."""
    if not proc_name:
        return None
    target_raw = proc_name.strip().lower()
    target_stem = _norm_proc_name(proc_name)
    if not target_stem:
        return None
    for prof in profiles:
        if not prof.enabled or not prof.process_name:
            continue
        p_raw = prof.process_name.strip().lower()
        if p_raw == target_raw or _norm_proc_name(p_raw) == target_stem:
            return prof
    return None


def compute_overlay_preset_position(
    preset: str,
    screen_rect: tuple[int, int, int, int],
    overlay_width: int = 520,
    overlay_height: int = 128,
    margin: int = 28,
) -> tuple[int, int]:
    """Compute a clean ``(x, y)`` anchor on ``screen_rect`` for a named corner/edge preset."""
    sx, sy, sw, sh = screen_rect
    key = (preset or "top-center").strip().lower()
    cx = sx + max(margin, (sw - overlay_width) // 2)
    left_x = sx + margin
    right_x = sx + max(margin, sw - overlay_width - margin)
    top_y = sy + margin
    bottom_y = sy + max(margin, sh - overlay_height - margin)

    mapping = {
        "top-left": (left_x, top_y),
        "top-center": (cx, top_y),
        "top-right": (right_x, top_y),
        "bottom-left": (left_x, bottom_y),
        "bottom-center": (cx, bottom_y),
        "bottom-right": (right_x, bottom_y),
    }
    return mapping.get(key, (cx, top_y))


_TASKBAR_TRAY_CLASSES = frozenset(
    {
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "toplevelwindowforoverflowxamlisland",
    }
)


def is_foreground_taskbar_or_tray() -> bool:
    """Return True if the active foreground window is the Windows taskbar or System Tray."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return False
        buf = ctypes.create_unicode_buffer(128)
        n = int(user32.GetClassNameW(wintypes.HWND(hwnd), buf, 128) or 0)
        if n <= 0:
            return False
        return buf.value.strip().lower() in _TASKBAR_TRAY_CLASSES
    except Exception:
        return False


def get_foreground_process_info(
    pid_cache: Optional[dict[int, str]] = None,
) -> tuple[int, Optional[str]]:
    """Return ``(pid, process_name)`` of the active Windows foreground window."""
    if sys.platform != "win32":
        return 0, None
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0, None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        pid_val = int(pid.value)
        if pid_val <= 0:
            return 0, None
        if pid_cache is not None and pid_val in pid_cache:
            return pid_val, pid_cache[pid_val]
        name = psutil.Process(pid_val).name()
        if pid_cache is not None and name:
            if len(pid_cache) > 256:
                pid_cache.clear()
            pid_cache[pid_val] = name
        return pid_val, name
    except Exception:
        return 0, None


def list_running_windowed_apps() -> list[tuple[str, str]]:
    """Return ``(process_name, window_title)`` for visible top-level desktop apps/games."""
    if sys.platform != "win32":
        return []
    own_pid = os.getpid()
    seen_procs: set[str] = set()
    results: list[tuple[str, str]] = []
    pid_cache: dict[int, str] = {}

    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = int(user32.GetWindowTextLengthW(hwnd) or 0)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = (buf.value or "").strip()
                if not title:
                    return True

                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                pid_val = int(pid.value)
                if pid_val <= 0 or pid_val == own_pid:
                    return True

                proc_name = pid_cache.get(pid_val)
                if proc_name is None:
                    try:
                        proc_name = psutil.Process(pid_val).name()
                    except Exception:
                        return True
                    pid_cache[pid_val] = proc_name

                low = proc_name.lower()
                if low in _SHELL_PROCESS_BLOCKLIST or low in seen_procs:
                    return True
                seen_procs.add(low)
                results.append((proc_name, title))
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
    except Exception as exc:
        logger.debug("Window enumeration skipped: %s", exc)

    results.sort(key=lambda item: item[0].lower())
    return results


class GameOverlayWatcher(QObject):
    """Lightweight 1s watcher that detects when a profiled game gains or loses focus.

    Ignores focus changes to LyricsLarper's own PID so clicking/dragging the Overlay to
    reposition it never deactivates the current game's profile.
    """

    active_profile_changed = Signal(object)  # Optional[GameOverlayProfile]

    def __init__(
        self,
        poll_interval_ms: int = 1000,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._own_pid = os.getpid()
        self._enabled = False
        self._profiles: list[GameOverlayProfile] = []
        self._active_key: Optional[str] = None
        self._pid_cache: dict[int, str] = {}

        self._timer = QTimer(self)
        self._timer.setInterval(max(400, int(poll_interval_ms)))
        self._timer.timeout.connect(self._poll_foreground)

    def configure(self, enabled: bool, profiles: Sequence[GameOverlayProfile]) -> None:
        self._enabled = bool(enabled)
        self._profiles = [p.normalized() for p in profiles if p.process_name]
        should_run = self._enabled and any(p.enabled for p in self._profiles)
        if should_run:
            if not self._timer.isActive():
                self._timer.start()
            self._poll_foreground()
        else:
            self._timer.stop()
            if self._active_key is not None:
                self._active_key = None
                self.active_profile_changed.emit(None)

    def stop(self) -> None:
        self._timer.stop()

    def _poll_foreground(self) -> None:
        if not self._enabled or not self._profiles:
            return
        pid, proc_name = get_foreground_process_info(self._pid_cache)
        # Keep the current game profile active while user interacts with/drags LyricsLarper
        # or clicks the Windows System Tray icon to unlock Click-Through.
        if pid == self._own_pid:
            return
        if self._active_key is not None and is_foreground_taskbar_or_tray():
            return

        matched = match_game_profile(proc_name, self._profiles)
        new_key = matched.process_name.lower() if matched is not None else None
        if new_key != self._active_key:
            self._active_key = new_key
            self.active_profile_changed.emit(matched)
