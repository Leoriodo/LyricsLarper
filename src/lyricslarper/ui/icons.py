"""Crisp vector QPainter icon library (Lucide / SF Symbols style) and smooth ghost IconButton."""

from __future__ import annotations

import math
from typing import Optional

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QPushButton, QWidget


def render_vector_icon(
    name: str,
    color: str | QColor = "#F1F5F9",
    size: int = 18,
    stroke_width: float = 1.8,
) -> QIcon:
    """Render a crisp 2x-supersampled geometric vector icon onto a QIcon."""
    scale = 2
    px = size * scale
    pixmap = QPixmap(px, px)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(scale)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    qcolor = QColor(color)
    pen = QPen(qcolor, stroke_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    s = float(size)
    m = s * 0.18  # margin
    cx, cy = s * 0.5, s * 0.5

    if name == "play":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        path = QPainterPath()
        x1 = s * 0.34
        x2 = s * 0.78
        y1 = s * 0.22
        y2 = s * 0.78
        path.moveTo(x1, y1)
        path.lineTo(x2, cy)
        path.lineTo(x1, y2)
        path.closeSubpath()
        painter.drawPath(path)

    elif name == "pause":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        bar_w = s * 0.19
        bar_h = s * 0.54
        top = (s - bar_h) * 0.5
        painter.drawRoundedRect(QRectF(s * 0.25, top, bar_w, bar_h), bar_w * 0.45, bar_w * 0.45)
        painter.drawRoundedRect(QRectF(s * 0.56, top, bar_w, bar_h), bar_w * 0.45, bar_w * 0.45)

    elif name == "minimize":
        painter.drawLine(QPointF(s * 0.24, cy), QPointF(s * 0.76, cy))

    elif name == "maximize":
        rect = QRectF(s * 0.18, s * 0.18, s * 0.64, s * 0.64)
        painter.drawRoundedRect(rect, s * 0.13, s * 0.13)

    elif name == "restore":
        front = QRectF(s * 0.17, s * 0.31, s * 0.50, s * 0.50)
        painter.drawRoundedRect(front, s * 0.10, s * 0.10)
        back_path = QPainterPath()
        back_path.moveTo(s * 0.34, s * 0.31)
        back_path.lineTo(s * 0.34, s * 0.19)
        back_path.lineTo(s * 0.81, s * 0.19)
        back_path.lineTo(s * 0.81, s * 0.66)
        back_path.lineTo(s * 0.67, s * 0.66)
        painter.drawPath(back_path)

    elif name == "close":
        o = s * 0.26
        painter.drawLine(QPointF(o, o), QPointF(s - o, s - o))
        painter.drawLine(QPointF(s - o, o), QPointF(o, s - o))

    elif name == "pin":
        # Minimal angled thumbtack
        painter.drawLine(QPointF(s * 0.22, s * 0.78), QPointF(s * 0.44, s * 0.56))
        head = QPainterPath()
        head.moveTo(s * 0.34, s * 0.44)
        head.lineTo(s * 0.56, s * 0.66)
        head.lineTo(s * 0.64, s * 0.54)
        head.lineTo(s * 0.74, s * 0.42)
        head.lineTo(s * 0.58, s * 0.26)
        head.lineTo(s * 0.46, s * 0.36)
        head.closeSubpath()
        painter.drawPath(head)

    elif name == "overlay":
        # Picture-in-Picture / mini HUD icon
        outer = QRectF(s * 0.16, s * 0.22, s * 0.68, s * 0.56)
        painter.drawRoundedRect(outer, s * 0.10, s * 0.10)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        inner = QRectF(s * 0.46, s * 0.48, s * 0.30, s * 0.22)
        painter.drawRoundedRect(inner, s * 0.06, s * 0.06)

    elif name == "expand":
        # Clean outward expand arrows (for returning from Overlay Mode)
        painter.drawLine(QPointF(s * 0.58, s * 0.42), QPointF(s * 0.78, s * 0.22))
        painter.drawLine(QPointF(s * 0.60, s * 0.22), QPointF(s * 0.78, s * 0.22))
        painter.drawLine(QPointF(s * 0.78, s * 0.22), QPointF(s * 0.78, s * 0.40))
        painter.drawLine(QPointF(s * 0.42, s * 0.58), QPointF(s * 0.22, s * 0.78))
        painter.drawLine(QPointF(s * 0.40, s * 0.78), QPointF(s * 0.22, s * 0.78))
        painter.drawLine(QPointF(s * 0.22, s * 0.78), QPointF(s * 0.22, s * 0.60))

    elif name == "ghost":
        # Pass-through / ghost click-through icon (dashed rounded box + pointer dot)
        dash_pen = QPen(qcolor, stroke_width * 0.9, Qt.PenStyle.DashLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(dash_pen)
        painter.drawRoundedRect(QRectF(s * 0.20, s * 0.20, s * 0.60, s * 0.60), s * 0.14, s * 0.14)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawEllipse(QRectF(cx - s * 0.10, cy - s * 0.10, s * 0.20, s * 0.20))

    elif name == "wave":
        # Crisp 4-bar audio waveform for Spot/Identify
        bars = [
            (0.22, 0.36, 0.64),
            (0.41, 0.20, 0.80),
            (0.60, 0.28, 0.72),
            (0.79, 0.40, 0.60),
        ]
        for bx, y1, y2 in bars:
            painter.drawLine(QPointF(s * bx, s * y1), QPointF(s * bx, s * y2))

    elif name == "history":
        # Clean clock + counter-clockwise arrow
        arc_rect = QRectF(m, m, s - 2 * m, s - 2 * m)
        painter.drawArc(arc_rect, -30 * 16, 300 * 16)
        painter.drawLine(QPointF(cx, cy), QPointF(cx, s * 0.33))
        painter.drawLine(QPointF(cx, cy), QPointF(s * 0.66, cy + s * 0.08))

    elif name == "palette":
        # Clean sparkle / theme palette circles
        painter.drawEllipse(QRectF(m, m, s - 2 * m, s - 2 * m))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        for dx, dy in [(-0.14, -0.10), (0.12, -0.14), (0.16, 0.08), (-0.08, 0.15)]:
            painter.drawEllipse(QRectF(cx + s * dx - 1.5, cy + s * dy - 1.5, 3.0, 3.0))

    elif name == "settings":
        # Crisp gear wheel
        outer_r = s * 0.34
        inner_r = s * 0.14
        painter.drawEllipse(QRectF(cx - inner_r, cy - inner_r, inner_r * 2, inner_r * 2))
        painter.drawEllipse(QRectF(cx - outer_r * 0.76, cy - outer_r * 0.76, outer_r * 1.52, outer_r * 1.52))
        for i in range(6):
            ang = math.radians(i * 60)
            x1 = cx + math.cos(ang) * (outer_r * 0.78)
            y1 = cy + math.sin(ang) * (outer_r * 0.78)
            x2 = cx + math.cos(ang) * (outer_r * 1.06)
            y2 = cy + math.sin(ang) * (outer_r * 1.06)
            painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    elif name == "more":
        # Horizontal three dots (•••)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        r = s * 0.075
        for bx in (0.24, 0.50, 0.76):
            painter.drawEllipse(QRectF(s * bx - r, cy - r, r * 2, r * 2))

    elif name == "chevron_down":
        painter.drawLine(QPointF(s * 0.28, s * 0.40), QPointF(cx, s * 0.62))
        painter.drawLine(QPointF(cx, s * 0.62), QPointF(s * 0.72, s * 0.40))

    painter.end()
    return QIcon(pixmap)


class IconButton(QPushButton):
    """Smooth circular ghost icon button with clean hover/checked/non-client hover states."""

    def __init__(
        self,
        icon_name: str,
        tooltip: str = "",
        size: int = 30,
        icon_size: int = 16,
        checkable: bool = False,
        danger_hover: bool = False,
        filled_primary: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._icon_size = icon_size
        self._danger_hover = danger_hover
        self._filled_primary = filled_primary
        self._hovered = False
        self._pressed = False
        self._has_badge = False
        self._accent_color = QColor("#38BDF8")

        self.setFixedSize(size, size)
        self.setCheckable(checkable)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        if tooltip:
            self.setToolTip(tooltip)

        self.toggled.connect(lambda _c: self._refresh_icon())
        self._refresh_icon()

    def set_icon_name(self, icon_name: str) -> None:
        if icon_name == self._icon_name:
            return
        self._icon_name = icon_name
        self._refresh_icon()
        self.update()

    def set_accent_color(self, hex_color: str) -> None:
        self._accent_color = QColor(hex_color)
        self._refresh_icon()
        self.update()

    def set_hovered(self, hovered: bool) -> None:
        hovered = bool(hovered)
        if hovered == self._hovered:
            return
        self._hovered = hovered
        self._refresh_icon()
        self.update()

    def clear_hover(self) -> None:
        self._pressed = False
        self.set_hovered(False)

    def set_badge(self, visible: bool) -> None:
        """Show or hide a subtle notification dot in the top-right corner (e.g. update available)."""
        visible = bool(visible)
        if visible == self._has_badge:
            return
        self._has_badge = visible
        self.update()

    def _refresh_icon(self) -> None:
        if not self.isEnabled():
            col = QColor(255, 255, 255, 80)
        elif self._filled_primary:
            col = QColor("#0B1020")
        elif self.isChecked() or self._hovered:
            col = QColor("#FFFFFF")
        else:
            col = QColor(241, 245, 249, 200)
        self.setIcon(render_vector_icon(self._icon_name, color=col, size=self._icon_size))
        self.setIconSize(QSize(self._icon_size, self._icon_size))

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.EnabledChange:
            self._refresh_icon()
            self.update()
        super().changeEvent(event)

    def enterEvent(self, event) -> None:
        self.set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.clear_hover()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        radius = rect.height() / 2.0

        # Background fill based on state (soft, borderless ghost aesthetic)
        bg: Optional[QColor] = None
        if not self.isEnabled():
            bg = QColor(255, 255, 255, 16) if self._filled_primary else None
        elif self._filled_primary:
            bg = QColor(255, 255, 255, 235 if not self._hovered else 255)
            if self._pressed:
                bg = QColor(226, 232, 240, 220)
        elif self._danger_hover and (self._hovered or self._pressed):
            bg = QColor(239, 68, 68, 220 if self._pressed else 185)
        elif self.isChecked():
            bg = QColor(self._accent_color)
            bg.setAlpha(110 if self._hovered else 80)
        elif self._pressed:
            bg = QColor(255, 255, 255, 48)
        elif self._hovered:
            bg = QColor(255, 255, 255, 32)

        painter.setPen(Qt.PenStyle.NoPen)
        if bg is not None:
            painter.setBrush(bg)
            painter.drawRoundedRect(rect, radius, radius)

        # Draw centered crisp icon
        icon = self.icon()
        if not icon.isNull():
            iw = self._icon_size
            ix = int(round((self.width() - iw) / 2.0))
            iy = int(round((self.height() - iw) / 2.0))
            icon.paint(painter, ix, iy, iw, iw)

        # Subtle top-right notification dot (e.g. update available on Settings button)
        if self._has_badge:
            dot_d = 6.5
            dx = self.width() - dot_d - 3.5
            dy = 3.5
            painter.setPen(QPen(QColor(15, 23, 42, 220), 1.4))
            painter.setBrush(QBrush(self._accent_color))
            painter.drawEllipse(QRectF(dx, dy, dot_d, dot_d))
