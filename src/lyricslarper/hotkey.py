"""Global hotkey listener using pynput, bridged safely to the Qt main thread."""

from __future__ import annotations

import logging
from typing import Callable, Optional

from PySide6.QtCore import QObject, Signal

from . import DEFAULT_CLICKTHROUGH_HOTKEY, DEFAULT_HOTKEY

logger = logging.getLogger(__name__)


class GlobalHotkeyBridge(QObject):
    """Listens for global hotkeys on a background thread and emits Qt Signals."""

    triggered = Signal()
    clickthrough_toggled = Signal()
    overlay_toggled = Signal()
    pause_toggled = Signal()
    nudge_back_triggered = Signal()
    nudge_fwd_triggered = Signal()
    error_occurred = Signal(str)

    def __init__(
        self,
        hotkey: str = DEFAULT_HOTKEY,
        clickthrough_hotkey: Optional[str] = DEFAULT_CLICKTHROUGH_HOTKEY,
        overlay_hotkey: Optional[str] = None,
        pause_hotkey: Optional[str] = None,
        nudge_back_hotkey: Optional[str] = None,
        nudge_fwd_hotkey: Optional[str] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._hotkey = (hotkey or "").strip()
        self._clickthrough_hotkey = (clickthrough_hotkey or "").strip() or None
        self._overlay_hotkey = (overlay_hotkey or "").strip() or None
        self._pause_hotkey = (pause_hotkey or "").strip() or None
        self._nudge_back_hotkey = (nudge_back_hotkey or "").strip() or None
        self._nudge_fwd_hotkey = (nudge_fwd_hotkey or "").strip() or None
        self._listener = None

    @property
    def hotkey(self) -> str:
        return self._hotkey

    @property
    def clickthrough_hotkey(self) -> Optional[str]:
        return self._clickthrough_hotkey

    def start(self) -> bool:
        """Start listening for the configured global hotkeys."""
        self.stop()
        try:
            from pynput import keyboard

            hotkeys_map: dict[str, Callable[[], None]] = {}
            seen_lower: set[str] = set()

            candidates = [
                (self._hotkey, self.triggered.emit),
                (self._clickthrough_hotkey, self.clickthrough_toggled.emit),
                (self._overlay_hotkey, self.overlay_toggled.emit),
                (self._pause_hotkey, self.pause_toggled.emit),
                (self._nudge_back_hotkey, self.nudge_back_triggered.emit),
                (self._nudge_fwd_hotkey, self.nudge_fwd_triggered.emit),
            ]
            for combo, callback in candidates:
                if not combo:
                    continue
                low = combo.lower()
                if low in seen_lower:
                    continue
                seen_lower.add(low)
                hotkeys_map[combo] = callback

            if not hotkeys_map:
                return False

            self._listener = keyboard.GlobalHotKeys(hotkeys_map)
            self._listener.daemon = True
            self._listener.start()
            logger.info("Registered global hotkeys: %s", ", ".join(hotkeys_map.keys()))
            return True
        except Exception as exc:
            msg = f"Failed to register global hotkeys: {exc}"
            logger.warning(msg)
            self.error_occurred.emit(msg)
            self._listener = None
            return False

    def stop(self) -> None:
        """Stop the global hotkey listener if running."""
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception as exc:
                logger.debug("Error stopping hotkey listener: %s", exc)
            finally:
                self._listener = None

    @staticmethod
    def human_readable(hotkey: Optional[str]) -> str:
        """Convert pynput syntax like '<ctrl>+<alt>+s' to 'Ctrl+Alt+S'."""
        if not hotkey:
            return ""
        parts = [p.strip().strip("<>") for p in hotkey.split("+") if p.strip()]
        pretty: list[str] = []
        mapping = {
            "ctrl": "Ctrl",
            "control": "Ctrl",
            "alt": "Alt",
            "shift": "Shift",
            "cmd": "Win",
            "win": "Win",
            "super": "Win",
        }
        for part in parts:
            low = part.lower()
            if low in mapping:
                pretty.append(mapping[low])
            elif len(part) == 1:
                pretty.append(part.upper())
            else:
                pretty.append(part.capitalize())
        return "+".join(pretty)
