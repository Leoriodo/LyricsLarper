"""DND-proof, non-focus-stealing in-app toast banner for borderless games & background spotting."""

from __future__ import annotations

import logging
import sys
from typing import Optional

import pyperclip
from PySide6.QtCore import QEvent, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import APP_NAME
from ..models import TrackInfo
from ..theme import hex_to_rgb

logger = logging.getLogger(__name__)


def is_windows_dnd_active() -> bool:
    """Return True if Windows Focus Assist / Do Not Disturb is currently suppressing toasts."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        state = ctypes.c_int(0)
        hr = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr != 0:
            return False
        # 5 == QUNS_ACCEPTS_NOTIFICATIONS; 2 (BUSY/game), 3 (D3D fullscreen), 4 (presentation),
        # 6 (quiet time) all suppress native toast banners.
        return state.value in (2, 3, 4, 6)
    except Exception:
        return False


class ToastBanner(QWidget):
    """Sleek floating bottom-right notification banner that never steals game focus."""

    open_lyrics_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._track: Optional[TrackInfo] = None
        self._accent_hex = "#38BDF8"
        self._base_rgb = (15, 23, 42)
        self._hovered = False

        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(348, 86)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

        self._build_ui()

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(12)

        self._cover_lbl = QLabel(self)
        self._cover_lbl.setFixedSize(54, 54)
        self._cover_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self._cover_lbl)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        text_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self._badge_lbl = QLabel(f"{APP_NAME} spotted", self)
        self._badge_lbl.setStyleSheet(
            "color: rgba(186, 230, 253, 0.86); font-size: 10px; font-weight: 700;"
        )
        text_col.addWidget(self._badge_lbl)

        self._title_lbl = QLabel("", self)
        self._title_lbl.setStyleSheet("color: #FFFFFF; font-size: 13px; font-weight: 700;")
        text_col.addWidget(self._title_lbl)

        self._artist_lbl = QLabel("", self)
        self._artist_lbl.setStyleSheet("color: rgba(203, 213, 225, 0.78); font-size: 11px;")
        text_col.addWidget(self._artist_lbl)

        root.addLayout(text_col, 1)

        btn_col = QVBoxLayout()
        btn_col.setContentsMargins(0, 0, 0, 0)
        btn_col.setSpacing(5)
        btn_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        btn_style = (
            "QPushButton { background-color: rgba(255, 255, 255, 0.10); color: #F8FAFC; "
            "border: none; border-radius: 8px; padding: 4px 10px; font-size: 10px; font-weight: 600; }"
            "QPushButton:hover { background-color: rgba(255, 255, 255, 0.22); color: #FFFFFF; }"
        )

        self._open_btn = QPushButton("Lyrics", self)
        self._open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._open_btn.setStyleSheet(btn_style)
        self._open_btn.clicked.connect(self._on_open_clicked)
        btn_col.addWidget(self._open_btn)

        self._copy_btn = QPushButton("Copy", self)
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._copy_btn.setStyleSheet(btn_style)
        self._copy_btn.clicked.connect(self._on_copy_clicked)
        btn_col.addWidget(self._copy_btn)

        root.addLayout(btn_col)

    def set_theme(self, accent_hex: str, base_rgb: tuple[int, int, int]) -> None:
        self._accent_hex = accent_hex
        self._base_rgb = base_rgb
        r, g, b = hex_to_rgb(accent_hex)
        self._badge_lbl.setStyleSheet(
            f"color: rgba({r}, {g}, {b}, 0.95); font-size: 10px; font-weight: 700;"
        )
        self.update()

    def show_track(
        self,
        track: TrackInfo,
        cover_pixmap: Optional[QPixmap] = None,
        duration_ms: int = 4500,
    ) -> None:
        """Display the floating banner without stealing keyboard/mouse focus."""
        self._track = track
        self._copy_btn.setText("Copy")

        fm_title = self._title_lbl.fontMetrics()
        fm_artist = self._artist_lbl.fontMetrics()
        self._title_lbl.setText(
            fm_title.elidedText(track.title or "Unknown Title", Qt.TextElideMode.ElideRight, 185)
        )
        self._artist_lbl.setText(
            fm_artist.elidedText(track.artist or "", Qt.TextElideMode.ElideRight, 185)
        )
        if cover_pixmap is not None and not cover_pixmap.isNull():
            self._cover_lbl.setPixmap(cover_pixmap)
        else:
            self._cover_lbl.clear()

        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = avail.right() - self.width() - 18
            y = avail.bottom() - self.height() - 18
            self.move(x, y)

        self.show()
        self.raise_()
        self._hide_timer.start(max(1500, int(duration_ms)))

    def _on_copy_clicked(self) -> None:
        if self._track is not None:
            try:
                pyperclip.copy(self._track.display_name)
                self._copy_btn.setText("Copied!")
            except Exception:
                pass
        self._hide_timer.start(1200)

    def _on_open_clicked(self) -> None:
        self._hide_timer.stop()
        self.hide()
        self.open_lyrics_requested.emit()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._hide_timer.stop()
            self.hide()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_open_clicked()
            event.accept()
            return
        super().mousePressEvent(event)

    def enterEvent(self, event) -> None:
        self._hovered = True
        self._hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        if self.isVisible():
            self._hide_timer.start(1800)
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        path = QPainterPath()
        path.addRoundedRect(rect, 16.0, 16.0)

        br, bg, bb = self._base_rgb
        ar, ag, ab = hex_to_rgb(self._accent_hex)

        grad = QLinearGradient(0, 0, self.width(), self.height())
        grad.setColorAt(0.0, QColor(min(255, int(br + ar * 0.16)), min(255, int(bg + ag * 0.16)), min(255, int(bb + ab * 0.16)), 238))
        grad.setColorAt(1.0, QColor(br, bg, bb, 244))
        painter.fillPath(path, QBrush(grad))

        painter.setPen(QPen(QColor(ar, ag, ab, 90), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 16.0, 16.0)
