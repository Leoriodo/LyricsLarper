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
        "gamebarftserver.exe",
        "sihost.exe",
        "taskhostw.exe",
        "ctfmon.exe",
        "runtimebroker.exe",
        "snippingtool.exe",
        "screenclippinghost.exe",
    }
)

_TRANSIENT_CHROME_PROCESSES = frozenset(
    {
        "searchhost.exe",
        "searchapp.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "textinputhost.exe",
        "nvidia overlay.exe",
        "gamebar.exe",
        "gamebarftserver.exe",
    }
)

_KNOWN_APP_NAMES: dict[str, str] = {
    "chrome": "Chrome",
    "msedge": "Edge",
    "firefox": "Firefox",
    "brave": "Brave",
    "opera": "Opera",
    "vivaldi": "Vivaldi",
    "helium": "Helium",
    "discord": "Discord",
    "spotify": "Spotify",
    "stremio": "Stremio",
    "stremio-shell-ng": "Stremio",
    "code": "VS Code",
    "deadlock": "Deadlock",
    "cs2": "CS2",
    "valorant": "VALORANT",
    "valorant-win64-shipping": "VALORANT",
    "league of legends": "League of Legends",
    "overwatch": "Overwatch",
    "r5apex": "Apex Legends",
    "fortniteclient-win64-shipping": "Fortnite",
    "vlc": "VLC",
    "mpv": "mpv",
}


def _norm_proc_name(name: str) -> str:
    cleaned = (name or "").strip().lower()
    if cleaned.endswith(".exe"):
        return cleaned[:-4]
    return cleaned


def is_shell_process(proc_name: Optional[str]) -> bool:
    """Return True if ``proc_name`` is a Windows shell/system utility rather than a user app/game."""
    if not proc_name:
        return True
    return proc_name.strip().lower() in _SHELL_PROCESS_BLOCKLIST


def derive_app_display_name(proc_name: str, window_title: str = "") -> str:
    """Build a short, clean human-readable name for a process/window."""
    stem = _norm_proc_name(proc_name)
    if stem in _KNOWN_APP_NAMES:
        return _KNOWN_APP_NAMES[stem]

    title = (window_title or "").strip()
    if (
        title
        and len(title) <= 24
        and " - " not in title
        and " | " not in title
        and " — " not in title
        and not title.lower().endswith(".exe")
    ):
        return title

    cleaned = stem
    for suffix in ("-win64-shipping", "-win32-shipping", "-shell-ng", "_x64", "-x64", "64"):
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix) + 2:
            cleaned = cleaned[: -len(suffix)]
            break
    cleaned = cleaned.replace("_", " ").replace("-", " ").strip()
    if not cleaned:
        return proc_name.strip()
    return cleaned.title() if cleaned.islower() else cleaned


def match_game_profile(
    proc_name: Optional[str],
    profiles: Sequence[GameOverlayProfile],
    require_auto_activate: bool = False,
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
        if require_auto_activate and not prof.auto_activate:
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


_SYSTEM_CHROME_CLASSES = frozenset(
    {
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "toplevelwindowforoverflowxamlisland",
        "taskswitchingwnd",
        "multitaskingviewframe",
        "xamlexplorerhostislandwindow",
    }
)


def is_foreground_system_chrome(proc_name: Optional[str] = None) -> bool:
    """Return True if the active foreground window is transient Windows UI (taskbar, tray, Start, Alt-Tab)."""
    if proc_name and proc_name.strip().lower() in _TRANSIENT_CHROME_PROCESSES:
        return True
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
        return buf.value.strip().lower() in _SYSTEM_CHROME_CLASSES
    except Exception:
        return False


def is_foreground_taskbar_or_tray() -> bool:
    """Backwards-compatible alias for :func:`is_foreground_system_chrome`."""
    return is_foreground_system_chrome()


def get_foreground_window_info(
    pid_cache: Optional[dict[int, str]] = None,
) -> tuple[int, Optional[str], str]:
    """Return ``(pid, process_name, window_title)`` of the active Windows foreground window."""
    if sys.platform != "win32":
        return 0, None, ""
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0, None, ""
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        pid_val = int(pid.value)
        if pid_val <= 0:
            return 0, None, ""
        title = ""
        try:
            length = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)) or 0)
            if 0 < length <= 256:
                tbuf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(wintypes.HWND(hwnd), tbuf, length + 1)
                title = (tbuf.value or "").strip()
        except Exception:
            title = ""
        if pid_cache is not None and pid_val in pid_cache:
            return pid_val, pid_cache[pid_val], title
        name = psutil.Process(pid_val).name()
        if pid_cache is not None and name:
            if len(pid_cache) > 256:
                pid_cache.clear()
            pid_cache[pid_val] = name
        return pid_val, name, title
    except Exception:
        return 0, None, ""


def get_foreground_process_info(
    pid_cache: Optional[dict[int, str]] = None,
) -> tuple[int, Optional[str]]:
    """Return ``(pid, process_name)`` of the active Windows foreground window."""
    pid_val, name, _title = get_foreground_window_info(pid_cache)
    return pid_val, name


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
    """Lightweight 1s watcher tracking foreground apps and auto-activating game overlay profiles.

    Ignores focus changes to LyricsLarper's own PID and transient Windows UI (Taskbar, Tray,
    Start menu, Alt-Tab switcher, Game Bar) so adjusting or unlocking the Overlay never drops
    the active game/app context.
    """

    active_profile_changed = Signal(object)  # Optional[GameOverlayProfile]
    foreground_app_changed = Signal(str, str)  # (process_name, window_title)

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
        self._last_app: Optional[tuple[str, str]] = None
        self._drag_active: bool = False
        self._pid_cache: dict[int, str] = {}

        self._timer = QTimer(self)
        self._timer.setInterval(max(400, int(poll_interval_ms)))
        self._timer.timeout.connect(self._poll_foreground)

    @property
    def last_foreground_app(self) -> Optional[tuple[str, str]]:
        """Most recently focused non-shell, non-LyricsLarper ``(process_name, window_title)``."""
        return self._last_app

    def set_drag_active(self, active: bool) -> None:
        """Pause foreground deactivation while the user is actively dragging the overlay."""
        self._drag_active = bool(active)

    def update_profiles(self, profiles: Sequence[GameOverlayProfile]) -> None:
        """Refresh the in-memory profile list without triggering an immediate focus re-poll."""
        self._profiles = [p.normalized() for p in profiles if p.process_name]

    def configure(
        self,
        enabled: bool,
        profiles: Sequence[GameOverlayProfile],
        re_poll: bool = True,
    ) -> None:
        self._enabled = bool(enabled)
        self._profiles = [p.normalized() for p in profiles if p.process_name]
        auto_active = self._enabled and any(p.enabled and p.auto_activate for p in self._profiles)
        if not auto_active and self._active_key is not None:
            self._active_key = None
            self.active_profile_changed.emit(None)
        if sys.platform == "win32":
            if not self._timer.isActive():
                self._timer.start()
            if re_poll:
                self._poll_foreground()

    def stop(self) -> None:
        self._timer.stop()

    def _poll_foreground(self) -> None:
        if self._drag_active:
            return
        pid, proc_name, win_title = get_foreground_window_info(self._pid_cache)
        # Keep the current game/app context alive while interacting with LyricsLarper
        # or transient Windows chrome (Taskbar, Tray, Start, Alt-Tab, Game Bar).
        if pid <= 0 or pid == self._own_pid or not proc_name:
            return
        if is_foreground_system_chrome(proc_name):
            return

        if not is_shell_process(proc_name):
            prev_key = self._last_app[0].lower() if self._last_app is not None else None
            self._last_app = (proc_name, win_title)
            if proc_name.lower() != prev_key:
                self.foreground_app_changed.emit(proc_name, win_title)

        auto_active = self._enabled and any(p.enabled and p.auto_activate for p in self._profiles)
        if not auto_active:
            return

        matched = match_game_profile(proc_name, self._profiles, require_auto_activate=True)
        new_key = matched.process_name.lower() if matched is not None else None
        if new_key != self._active_key:
            self._active_key = new_key
            self.active_profile_changed.emit(matched)
