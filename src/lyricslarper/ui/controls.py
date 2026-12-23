"""Reusable modern Fluent/Glass UI controls (ToggleSwitch, SettingsCard, SegmentedTabs, HotkeyCapture)."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QKeyEvent, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..hotkey import GlobalHotkeyBridge
from ..theme import hex_to_rgb


class IgnoreWheelFilter(QObject):
    """Prevents mouse-wheel scrolling from accidentally changing sliders/combos inside a scroll area."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel:
            event.ignore()
            return True
        return super().eventFilter(watched, event)


class ToggleSwitch(QAbstractButton):
    """Compact Windows 11 / iOS-style pill toggle switch."""

    def __init__(
        self,
        checked: bool = False,
        accent_hex: str = "#38BDF8",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(bool(checked))
        self._accent_hex = accent_hex
        self._hovered = False
        self.setFixedSize(38, 20)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def set_ui_scale(self, scale: float) -> None:
        s = max(1.0, min(1.5, float(scale)))
        w = int(round(38 * (1.0 + (s - 1.0) * 0.55)))
        h = int(round(20 * (1.0 + (s - 1.0) * 0.55)))
        if self.width() != w or self.height() != h:
            self.setFixedSize(w, h)
            self.update()

    def set_accent_color(self, hex_color: str) -> None:
        if hex_color != self._accent_hex:
            self._accent_hex = hex_color
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = float(self.width())
        h = float(self.height())
        radius = h / 2.0
        enabled = self.isEnabled()
        checked = self.isChecked()

        if checked:
            r, g, b = hex_to_rgb(self._accent_hex)
            alpha = (235 if self._hovered else 210) if enabled else 95
            track_color = QColor(r, g, b, alpha)
            border_color = QColor(r, g, b, 255 if enabled else 110)
        else:
            alpha = (54 if self._hovered else 36) if enabled else 20
            track_color = QColor(255, 255, 255, alpha)
            border_color = QColor(255, 255, 255, 58 if self._hovered else 36)

        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        painter.setPen(QPen(border_color, 1.0))
        painter.setBrush(track_color)
        painter.drawRoundedRect(rect, radius, radius)

        thumb_d = h - 6.0
        thumb_x = (w - thumb_d - 3.0) if checked else 3.0
        thumb_y = 3.0
        thumb_alpha = 255 if enabled else 135
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, thumb_alpha))
        painter.drawEllipse(QRectF(thumb_x, thumb_y, thumb_d, thumb_d))


class SettingToggleRow(QWidget):
    """Clickable horizontal setting row with title, optional subtitle, and right-aligned ToggleSwitch."""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        checked: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self._title_lbl = QLabel(title, self)
        self._title_lbl.setObjectName("SettingRowTitle")
        self._title_lbl.setWordWrap(True)
        text_col.addWidget(self._title_lbl)

        self._sub_lbl: Optional[QLabel] = None
        if subtitle:
            self._sub_lbl = QLabel(subtitle, self)
            self._sub_lbl.setObjectName("SettingRowSub")
            self._sub_lbl.setWordWrap(True)
            text_col.addWidget(self._sub_lbl)

        row.addLayout(text_col, 1)

        self.switch = ToggleSwitch(checked=checked, parent=self)
        self.switch.toggled.connect(self.toggled.emit)
        row.addWidget(self.switch, 0, Qt.AlignmentFlag.AlignVCenter)

    def isChecked(self) -> bool:
        return self.switch.isChecked()

    def setChecked(self, checked: bool) -> None:
        self.switch.setChecked(bool(checked))

    def setEnabled(self, enabled: bool) -> None:
        super().setEnabled(enabled)
        self.switch.setEnabled(enabled)

    def set_accent_color(self, hex_color: str) -> None:
        self.switch.set_accent_color(hex_color)

    def set_ui_scale(self, scale: float) -> None:
        self.switch.set_ui_scale(scale)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.isEnabled()
            and self.rect().contains(event.position().toPoint())
            and not self.switch.geometry().contains(event.position().toPoint())
        ):
            self.switch.toggle()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class SettingsCard(QFrame):
    """Subtle frosted container grouping related settings cleanly."""

    def __init__(
        self,
        title: str = "",
        badge: Optional[QWidget] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SettingsCard")

        self.body_layout = QVBoxLayout(self)
        self.body_layout.setContentsMargins(14, 12, 14, 12)
        self.body_layout.setSpacing(10)

        if title or badge is not None:
            header = QHBoxLayout()
            header.setContentsMargins(0, 0, 0, 2)
            header.setSpacing(6)
            if title:
                lbl = QLabel(title.upper(), self)
                lbl.setObjectName("SettingsCardTitle")
                header.addWidget(lbl)
            header.addStretch(1)
            if badge is not None:
                header.addWidget(badge)
            self.body_layout.addLayout(header)


class SegmentedTabs(QFrame):
    """Pill-style segmented tab bar for switching preferences categories."""

    current_changed = Signal(int)

    def __init__(self, labels: list[str], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("SegmentedBar")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(3)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: list[QPushButton] = []

        for idx, text in enumerate(labels):
            btn = QPushButton(text, self)
            btn.setObjectName("SegmentedTabBtn")
            btn.setCheckable(True)
            btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self._group.addButton(btn, idx)
            self._buttons.append(btn)
            layout.addWidget(btn)

        if self._buttons:
            self._buttons[0].setChecked(True)
        self._group.idClicked.connect(self.current_changed.emit)

    def set_current_index(self, index: int) -> None:
        if 0 <= index < len(self._buttons):
            self._buttons[index].setChecked(True)

    def current_index(self) -> int:
        return self._group.checkedId()


_QT_SPECIAL_KEYS: dict[int, str] = {
    int(Qt.Key.Key_Space): "<space>",
    int(Qt.Key.Key_Tab): "<tab>",
    int(Qt.Key.Key_Return): "<enter>",
    int(Qt.Key.Key_Enter): "<enter>",
    int(Qt.Key.Key_Backspace): "<backspace>",
    int(Qt.Key.Key_Delete): "<delete>",
    int(Qt.Key.Key_Insert): "<insert>",
    int(Qt.Key.Key_Home): "<home>",
    int(Qt.Key.Key_End): "<end>",
    int(Qt.Key.Key_PageUp): "<page_up>",
    int(Qt.Key.Key_PageDown): "<page_down>",
    int(Qt.Key.Key_Up): "<up>",
    int(Qt.Key.Key_Down): "<down>",
    int(Qt.Key.Key_Left): "<left>",
    int(Qt.Key.Key_Right): "<right>",
    int(Qt.Key.Key_Pause): "<pause>",
}
for _fn in range(1, 13):
    _QT_SPECIAL_KEYS[int(getattr(Qt.Key, f"Key_F{_fn}"))] = f"<f{_fn}>"

_MODIFIER_ONLY_KEYS = {
    int(Qt.Key.Key_Control),
    int(Qt.Key.Key_Shift),
    int(Qt.Key.Key_Alt),
    int(Qt.Key.Key_AltGr),
    int(Qt.Key.Key_Meta),
    int(Qt.Key.Key_Super_L),
    int(Qt.Key.Key_Super_R),
    int(Qt.Key.Key_CapsLock),
    int(Qt.Key.Key_NumLock),
}


def qt_key_event_to_pynput(event: QKeyEvent) -> Optional[str]:
    """Convert a Qt key press event into a pynput hotkey string (e.g. '<ctrl>+<alt>+o')."""
    key = int(event.key())
    if key in _MODIFIER_ONLY_KEYS or key == int(Qt.Key.Key_unknown):
        return None

    mods = event.modifiers()
    parts: list[str] = []
    if mods & Qt.KeyboardModifier.ControlModifier:
        parts.append("<ctrl>")
    if mods & Qt.KeyboardModifier.AltModifier:
        parts.append("<alt>")
    if mods & Qt.KeyboardModifier.ShiftModifier:
        parts.append("<shift>")
    if mods & Qt.KeyboardModifier.MetaModifier:
        parts.append("<cmd>")

    if key in _QT_SPECIAL_KEYS:
        token = _QT_SPECIAL_KEYS[key]
    elif int(Qt.Key.Key_A) <= key <= int(Qt.Key.Key_Z):
        token = chr(key).lower()
    elif int(Qt.Key.Key_0) <= key <= int(Qt.Key.Key_9):
        token = chr(key)
    elif 33 <= key <= 126:
        token = chr(key).lower()
    else:
        return None

    # Require at least one modifier unless it's a function key (<f1>..<f12>)
    if not parts and not (token.startswith("<f") and token.endswith(">")):
        return None

    parts.append(token)
    return "+".join(parts)


class HotkeyCaptureButton(QWidget):
    """Click-to-record hotkey control with optional clear ('×') button."""

    hotkey_changed = Signal(str)

    def __init__(
        self,
        value: str = "",
        allow_clear: bool = True,
        placeholder: str = "Not set",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._value = (value or "").strip()
        self._allow_clear = bool(allow_clear)
        self._placeholder = placeholder
        self._recording = False

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)

        self._btn = QPushButton("", self)
        self._btn.setObjectName("HotkeyCaptureBtn")
        self._btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._btn.setToolTip("Click, then press a key combination (Esc to cancel)")
        self._btn.clicked.connect(self._toggle_recording)
        self._btn.installEventFilter(self)
        row.addWidget(self._btn, 1)

        self._clear_btn = QPushButton("×", self)
        self._clear_btn.setObjectName("HotkeyClearBtn")
        self._clear_btn.setFixedSize(26, 28)
        self._clear_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._clear_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._clear_btn.setToolTip("Clear shortcut")
        self._clear_btn.clicked.connect(self._clear_value)
        row.addWidget(self._clear_btn)

        self._refresh_display()

    def text(self) -> str:
        return self._value

    def setText(self, value: str) -> None:
        self._value = (value or "").strip()
        self._recording = False
        self._refresh_display()

    def set_ui_scale(self, scale: float) -> None:
        s = max(1.0, min(1.6, float(scale)))
        self._clear_btn.setFixedSize(int(round(26 * s)), int(round(28 * s)))

    def _refresh_display(self) -> None:
        self._btn.setProperty("recording", "true" if self._recording else "false")
        self._btn.setProperty("empty", "true" if (not self._value and not self._recording) else "false")
        if self._recording:
            self._btn.setText("Press keys… (Esc)")
        elif self._value:
            self._btn.setText(GlobalHotkeyBridge.human_readable(self._value))
        else:
            self._btn.setText(self._placeholder)
        self._clear_btn.setVisible(self._allow_clear and bool(self._value) and not self._recording)
        self._btn.style().unpolish(self._btn)
        self._btn.style().polish(self._btn)
        self._btn.update()

    def _toggle_recording(self) -> None:
        self._recording = not self._recording
        self._refresh_display()
        if self._recording:
            self._btn.setFocus(Qt.FocusReason.MouseFocusReason)

    def _clear_value(self) -> None:
        if not self._allow_clear or not self._value:
            return
        self._value = ""
        self._recording = False
        self._refresh_display()
        self.hotkey_changed.emit("")

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._btn:
            if event.type() == QEvent.Type.KeyPress and self._recording:
                key_ev = event  # type: ignore[assignment]
                assert isinstance(key_ev, QKeyEvent)
                if key_ev.key() == Qt.Key.Key_Escape:
                    self._recording = False
                    self._refresh_display()
                    return True
                if (
                    self._allow_clear
                    and key_ev.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete)
                    and not key_ev.modifiers()
                ):
                    self._clear_value()
                    return True
                combo = qt_key_event_to_pynput(key_ev)
                if combo:
                    self._value = combo
                    self._recording = False
                    self._refresh_display()
                    self.hotkey_changed.emit(combo)
                return True
            if event.type() == QEvent.Type.FocusOut and self._recording:
                self._recording = False
                self._refresh_display()
        return super().eventFilter(watched, event)
