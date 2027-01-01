"""Smooth auto-scrolling synced lyrics view and plain-lyrics fallback widget."""

from __future__ import annotations

from collections import OrderedDict
import html
import time
from typing import Optional

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPixmap,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..models import LyricLine, LyricsResult, find_active_line_index
from ..romanizer import normalize_romanization_mode, romanize_lines
from ..theme import (
    hex_to_rgb,
    normalize_font_family,
    normalize_hex_color,
    normalize_optional_hex_color,
)
from ..translator import normalize_translation_target


def _shadow_rgb_for_text(r: int, g: int, b: int) -> tuple[int, int, int]:
    """Use a dark shadow for light/mid text and a soft light halo for very dark text."""
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return (255, 255, 255) if luma < 65.0 else (0, 0, 0)


def compute_karaoke_colors(
    text_color_hex: str,
    accent_hex: str,
    transparent_mode: bool = False,
    karaoke_color_hex: str = "",
) -> tuple[QColor, QColor]:
    """Return ``(unsung_color, sung_highlight_color)`` for karaoke progress sweep."""
    tr, tg, tb = hex_to_rgb(text_color_hex)
    custom_k = normalize_optional_hex_color(karaoke_color_hex)
    if custom_k:
        kr, kg, kb = hex_to_rgb(custom_k)
        unsung = QColor(tr, tg, tb, 134 if transparent_mode else 112)
        sung = QColor(kr, kg, kb, 255)
        return unsung, sung
    if normalize_hex_color(text_color_hex, "#FFFFFF") == "#FFFFFF":
        # Default white lyrics: sweep from crisp muted white into a luminous tint of the theme accent
        ar, ag, ab = hex_to_rgb(accent_hex)
        hr = min(255, int(round(ar * 0.78 + 255 * 0.22)))
        hg = min(255, int(round(ag * 0.78 + 255 * 0.22)))
        hb = min(255, int(round(ab * 0.78 + 255 * 0.22)))
        unsung = QColor(255, 255, 255, 138 if transparent_mode else 118)
        sung = QColor(hr, hg, hb, 255)
        return unsung, sung
    # Custom lyric font color: sweep from dimmed tinted base into 100% vivid chosen color
    unsung = QColor(tr, tg, tb, 120 if transparent_mode else 102)
    sung = QColor(tr, tg, tb, 255)
    return unsung, sung


# Bounded LRU cache for shaped QTextLayout instances so 40ms karaoke ticks do zero text shaping
_TEXT_LAYOUT_CACHE: "OrderedDict[tuple[str, str, int, int, int], tuple[QTextLayout, list, float, list[float], float]]" = OrderedDict()
_TEXT_LAYOUT_CACHE_MAX = 24


def _get_shaped_text_layout(
    text: str,
    font: QFont,
    avail_w: int,
) -> tuple[QTextLayout, list, float, list[float], float]:
    key = (text, font.family(), font.pixelSize(), int(font.weight()), int(avail_w))
    cached = _TEXT_LAYOUT_CACHE.get(key)
    if cached is not None:
        _TEXT_LAYOUT_CACHE.move_to_end(key)
        return cached

    layout = QTextLayout(text, font)
    opt = QTextOption(Qt.AlignmentFlag.AlignHCenter)
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(opt)

    vlines = []
    y_acc = 0.0
    layout.beginLayout()
    while True:
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(float(avail_w))
        line.setPosition(QPointF(0.0, y_acc))
        vlines.append(line)
        y_acc += line.height()
    layout.endLayout()

    widths = [max(1.0, vl.naturalTextWidth()) for vl in vlines]
    total_w = sum(widths)
    entry = (layout, vlines, y_acc, widths, total_w)
    _TEXT_LAYOUT_CACHE[key] = entry
    while len(_TEXT_LAYOUT_CACHE) > _TEXT_LAYOUT_CACHE_MAX:
        _TEXT_LAYOUT_CACHE.popitem(last=False)
    return entry


def draw_karaoke_wrapped_text(
    painter: QPainter,
    rect: QRect,
    text: str,
    font: QFont,
    progress: float,
    unsung_color: QColor,
    sung_color: QColor,
    shadow_color: Optional[QColor] = None,
    shadow_offsets: tuple[tuple[int, int], ...] = (),
) -> float:
    """Draw centered word-wrapped text with true line-by-line left-to-right karaoke fill.

    Uses a bounded QTextLayout cache so 40ms karaoke sweep ticks perform zero text shaping.
    Returns the rendered block height in pixels.
    """
    if not text or rect.width() <= 4:
        return 0.0

    layout, vlines, y_acc, widths, total_w = _get_shaped_text_layout(text, font, rect.width())
    if not vlines or y_acc <= 0.0:
        return 0.0

    origin_x = float(rect.x())
    origin_y = float(rect.y()) + max(0.0, (float(rect.height()) - y_acc) / 2.0)
    origin = QPointF(origin_x, origin_y)

    # 1. Optional contrasting drop shadow / outline (Transparent Mode)
    if shadow_color is not None and shadow_offsets:
        painter.setPen(shadow_color)
        for dx, dy in shadow_offsets:
            layout.draw(painter, QPointF(origin_x + dx, origin_y + dy))

    # 2. Unsung base layer
    painter.setPen(unsung_color)
    layout.draw(painter, origin)

    # 3. Sung highlight sweep clipped smoothly across each visual line in order
    prog = max(0.0, min(1.0, float(progress)))
    if prog > 0.001 and total_w > 0.0:
        filled_px = total_w * prog
        consumed = 0.0
        painter.setPen(sung_color)
        for vl, w in zip(vlines, widths):
            if filled_px <= consumed:
                break
            line_fill = min(w, filled_px - consumed)
            nat = vl.naturalTextRect()
            clip = QRectF(
                origin_x + nat.x() - 2.0,
                origin_y + nat.y() - 2.0,
                line_fill + 3.0,
                nat.height() + 4.0,
            )
            painter.save()
            painter.setClipRect(clip)
            vl.draw(painter, origin)
            painter.restore()
            consumed += w

    return y_acc


def compute_line_karaoke_progress(
    lines: list[LyricLine],
    active_index: int,
    current_time: float,
) -> float:
    """Compute smooth 0.0..1.0 sung progress within the active lyric line.

    When Enhanced LRC word-level timestamps (``cur_line.words``) are available, interpolates
    word-by-word with exact vocal timing; otherwise interpolates smoothly across the line.
    """
    if not lines or active_index < 0 or active_index >= len(lines):
        return 0.0
    cur_line = lines[active_index]
    start_t = cur_line.time_sec
    if current_time <= start_t:
        return 0.0

    if active_index + 1 < len(lines):
        raw_dur = lines[active_index + 1].time_sec - start_t
    else:
        raw_dur = 4.5
    if raw_dur > 10.0:
        line_dur = max(2.8, min(9.5, 1.2 + len(cur_line.text.strip()) * 0.11))
    else:
        line_dur = max(0.35, raw_dur)
    line_end = start_t + line_dur

    # Word-by-word Enhanced LRC timing when available
    if cur_line.words:
        words = cur_line.words
        weights = [max(1, len(w.text)) for w in words]
        total_weight = float(sum(weights))
        if total_weight > 0.0:
            acc_weight = 0.0
            for idx, w in enumerate(words):
                w_start = w.time_sec
                w_end = words[idx + 1].time_sec if idx + 1 < len(words) else line_end
                if w_end <= w_start:
                    w_end = w_start + 0.18
                if current_time < w_start:
                    return max(0.0, min(1.0, acc_weight / total_weight))
                if current_time < w_end:
                    frac = (current_time - w_start) / max(0.05, w_end - w_start)
                    return max(0.0, min(1.0, (acc_weight + weights[idx] * frac) / total_weight))
                acc_weight += weights[idx]
            return 1.0

    return max(0.0, min(1.0, (current_time - start_t) / line_dur))


def _apply_text_shadow(
    widget: QWidget,
    enabled: bool,
    blur: float = 10.0,
    alpha: int = 230,
    shadow_rgb: tuple[int, int, int] = (0, 0, 0),
) -> None:
    """Attach or remove a crisp drop shadow so transparent floating text stays legible."""
    if not enabled:
        if widget.graphicsEffect() is not None:
            widget.setGraphicsEffect(None)
        return
    effect = widget.graphicsEffect()
    if not isinstance(effect, QGraphicsDropShadowEffect):
        effect = QGraphicsDropShadowEffect(widget)
        widget.setGraphicsEffect(effect)
    effect.setBlurRadius(blur)
    effect.setOffset(0.0, 1.5)
    effect.setColor(QColor(shadow_rgb[0], shadow_rgb[1], shadow_rgb[2], alpha))


class LyricLineLabel(QLabel):
    """A single clickable lyric line with active/past/upcoming visual states."""

    line_clicked = Signal(float)

    def __init__(
        self,
        line: LyricLine,
        parent: Optional[QWidget] = None,
        accent_hex: str = "#38BDF8",
        active_font_size: int = 19,
        font_family: str = "",
        text_color_hex: str = "#FFFFFF",
        transparent_mode: bool = False,
        ui_scale: float = 1.0,
        romanized_text: str = "",
        romanization_mode: str = "off",
        translated_text: str = "",
        karaoke_sweep: bool = True,
        karaoke_color_hex: str = "",
    ) -> None:
        display_text = line.text if line.text.strip() else "♪  •  •  •  ♪"
        super().__init__(display_text, parent)
        self.time_sec = line.time_sec
        self._orig_text = display_text
        self._rom_text = (romanized_text or "").strip()
        self._rom_mode = normalize_romanization_mode(romanization_mode)
        self._trans_text = (translated_text or "").strip()
        self._primary_text = display_text
        self._sub_text = ""
        self._trans_sub_text = ""
        self._state = "upcoming"
        self._hovered = False
        self._accent_hex = accent_hex
        self._active_font_size = active_font_size
        self._font_family = normalize_font_family(font_family)
        self._text_color_hex = normalize_hex_color(text_color_hex, "#FFFFFF")
        self._transparent_mode = bool(transparent_mode)
        self._ui_scale = max(1.0, min(1.6, float(ui_scale)))
        self._karaoke_sweep = bool(karaoke_sweep)
        self._karaoke_color_hex = normalize_optional_hex_color(karaoke_color_hex)
        self._karaoke_progress: float = 0.0

        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.setToolTip(f"Click to sync lyrics to {int(line.time_sec // 60)}:{int(line.time_sec % 60):02d}")
        self._sync_display_strings()
        self._apply_style()

    def set_romanization(self, romanized_text: str, mode: str) -> None:
        rom = (romanized_text or "").strip()
        norm_mode = normalize_romanization_mode(mode)
        if rom == self._rom_text and norm_mode == self._rom_mode:
            return
        self._rom_text = rom
        self._rom_mode = norm_mode
        self._sync_display_strings()
        self._apply_style()

    def set_translation(self, translated_text: str) -> None:
        tr = (translated_text or "").strip()
        if tr == self._trans_text:
            return
        self._trans_text = tr
        self._sync_display_strings()
        self._apply_style()

    def _sync_display_strings(self) -> None:
        if self._rom_mode == "replace" and self._rom_text:
            self._primary_text = self._rom_text
            self._sub_text = ""
        elif self._rom_mode == "dual" and self._rom_text:
            self._primary_text = self._orig_text
            self._sub_text = self._rom_text
        else:
            self._primary_text = self._orig_text
            self._sub_text = ""
        # Avoid repeating identical text as translation
        if self._trans_text and self._trans_text.lower() != self._primary_text.lower():
            self._trans_sub_text = self._trans_text
        else:
            self._trans_sub_text = ""

    def set_karaoke_progress(self, progress: float) -> None:
        clamped = max(0.0, min(1.0, float(progress)))
        if abs(clamped - self._karaoke_progress) >= 0.008 or (
            clamped in (0.0, 1.0) and clamped != self._karaoke_progress
        ):
            self._karaoke_progress = clamped
            if self._state == "active" and self._karaoke_sweep:
                self.update()

    def _update_label_text(self) -> None:
        has_extras = bool(self._sub_text or self._trans_sub_text)
        if not has_extras:
            self.setTextFormat(Qt.TextFormat.PlainText)
            self.setText(self._primary_text)
            return

        if self._transparent_mode or (self._state == "active" and self._karaoke_sweep):
            # Plain multi-line string gives QLabel exact sizeHint; paintEvent renders styled text
            self.setTextFormat(Qt.TextFormat.PlainText)
            parts = [self._primary_text]
            if self._sub_text:
                parts.append(self._sub_text)
            if self._trans_sub_text:
                parts.append(self._trans_sub_text)
            self.setText("\n".join(parts))
            return

        tr, tg, tb = hex_to_rgb(self._text_color_hex)
        s = self._ui_scale
        base_px = (
            int(round(self._active_font_size * s))
            if self._state == "active"
            else (
                max(12, int(round((self._active_font_size - 4) * s)))
                if self._state == "next"
                else max(11, int(round((self._active_font_size - 5) * s)))
            )
        )
        sub_px = max(10, int(round(base_px * 0.72)))
        sub_alpha = 0.78 if self._state == "active" else (0.58 if self._state == "next" else 0.42)
        trans_px = max(10, int(round(base_px * 0.66)))
        trans_alpha = 0.68 if self._state == "active" else (0.48 if self._state == "next" else 0.34)
        html_parts = [f"<div>{html.escape(self._primary_text)}</div>"]
        if self._sub_text:
            html_parts.append(
                f'<div style="font-size:{sub_px}px; font-weight:500; '
                f'color:rgba({tr},{tg},{tb},{sub_alpha}); margin-top:2px;">'
                f"{html.escape(self._sub_text)}</div>"
            )
        if self._trans_sub_text:
            html_parts.append(
                f'<div style="font-size:{trans_px}px; font-style:italic; font-weight:400; '
                f'color:rgba({tr},{tg},{tb},{trans_alpha}); margin-top:2px;">'
                f"{html.escape(self._trans_sub_text)}</div>"
            )
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setText("".join(html_parts))

    def set_theme_style(
        self,
        accent_hex: str,
        active_font_size: int,
        font_family: str = "",
        text_color_hex: str = "#FFFFFF",
        transparent_mode: bool = False,
        ui_scale: float = 1.0,
        karaoke_sweep: bool = True,
        karaoke_color_hex: str = "",
    ) -> None:
        new_size = max(15, min(26, int(active_font_size)))
        new_family = normalize_font_family(font_family)
        new_color = normalize_hex_color(text_color_hex, "#FFFFFF")
        new_trans = bool(transparent_mode)
        new_scale = max(1.0, min(1.6, float(ui_scale)))
        new_sweep = bool(karaoke_sweep)
        new_kcol = normalize_optional_hex_color(karaoke_color_hex)
        if (
            accent_hex == self._accent_hex
            and new_size == self._active_font_size
            and new_family == self._font_family
            and new_color == self._text_color_hex
            and new_trans == self._transparent_mode
            and abs(new_scale - self._ui_scale) < 0.005
            and new_sweep == self._karaoke_sweep
            and new_kcol == self._karaoke_color_hex
        ):
            return
        self._accent_hex = accent_hex
        self._active_font_size = new_size
        self._font_family = new_family
        self._text_color_hex = new_color
        self._transparent_mode = new_trans
        self._ui_scale = new_scale
        self._karaoke_sweep = new_sweep
        self._karaoke_color_hex = new_kcol
        self._apply_style()

    def set_visual_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        if state != "active":
            self._karaoke_progress = 0.0
        self._apply_style()

    def _apply_style(self) -> None:
        r, g, b = hex_to_rgb(self._accent_hex)
        tr, tg, tb = hex_to_rgb(self._text_color_hex)
        hover_bg = "rgba(255, 255, 255, 0.08)" if self._hovered else "transparent"
        s = self._ui_scale
        active_px = int(round(self._active_font_size * s))
        next_px = max(12, int(round((self._active_font_size - 4) * s)))
        other_px = max(11, int(round((self._active_font_size - 5) * s)))
        pad_act_x, pad_act_y = int(round(18 * s)), int(round(10 * s))
        pad_oth_x, pad_nxt_y, pad_oth_y = int(round(16 * s)), int(round(7 * s)), int(round(6 * s))
        font_rule = f'font-family: "{self._font_family}";' if self._font_family else ""

        if self._state == "active":
            active_bg = hover_bg if self._transparent_mode else f"rgba({r}, {g}, {b}, 0.14)"
            self.setStyleSheet(
                f"""
                QLabel {{
                    color: rgb({tr}, {tg}, {tb});
                    {font_rule}
                    font-size: {active_px}px;
                    font-weight: 700;
                    background-color: {active_bg};
                    border: none;
                    border-radius: 14px;
                    padding: {pad_act_y}px {pad_act_x}px;
                }}
                """
            )
        elif self._state == "next":
            next_alpha = 0.86 if self._transparent_mode else 0.70
            self.setStyleSheet(
                f"""
                QLabel {{
                    color: rgba({tr}, {tg}, {tb}, {next_alpha});
                    {font_rule}
                    font-size: {next_px}px;
                    font-weight: 500;
                    background-color: {hover_bg};
                    border-radius: 12px;
                    padding: {pad_nxt_y}px {pad_oth_x}px;
                }}
                """
            )
        elif self._state == "past":
            past_alpha = 0.46 if self._transparent_mode else 0.34
            self.setStyleSheet(
                f"""
                QLabel {{
                    color: rgba({tr}, {tg}, {tb}, {past_alpha});
                    {font_rule}
                    font-size: {other_px}px;
                    font-weight: 400;
                    background-color: {hover_bg};
                    border-radius: 12px;
                    padding: {pad_oth_y}px {pad_oth_x}px;
                }}
                """
            )
        else:  # upcoming
            up_alpha = 0.68 if self._transparent_mode else 0.54
            self.setStyleSheet(
                f"""
                QLabel {{
                    color: rgba({tr}, {tg}, {tb}, {up_alpha});
                    {font_rule}
                    font-size: {other_px}px;
                    font-weight: 500;
                    background-color: {hover_bg};
                    border-radius: 12px;
                    padding: {pad_oth_y}px {pad_oth_x}px;
                }}
                """
            )
        self._update_label_text()

    def paintEvent(self, event) -> None:
        use_karaoke = self._state == "active" and self._karaoke_sweep
        if not self._transparent_mode and not use_karaoke:
            super().paintEvent(event)
            return

        # Zero-allocation QPainter rendering for Transparent Mode and/or Karaoke Sweep Highlight
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        r, g, b = hex_to_rgb(self._accent_hex)
        if not self._transparent_mode and self._state == "active":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(r, g, b, 36))
            painter.drawRoundedRect(self.rect(), 14, 14)
        elif self._hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 20))
            radius = 14 if self._state == "active" else 12
            painter.drawRoundedRect(self.rect(), radius, radius)

        s = self._ui_scale
        pad_x = int(round((18 if self._state == "active" else 16) * s))
        pad_y = int(round((10 if self._state == "active" else (7 if self._state == "next" else 6)) * s))
        text_rect = QRect(
            pad_x,
            pad_y,
            max(10, self.width() - 2 * pad_x),
            max(10, self.height() - 2 * pad_y),
        )
        flags = int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap)

        tr, tg, tb = hex_to_rgb(self._text_color_hex)
        sr, sg, sb = _shadow_rgb_for_text(tr, tg, tb)
        if self._state == "active":
            fg_alpha, sh_alpha = 255, 225
            offsets = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, 2), (0, 2), (1, 2))
        elif self._state == "next":
            fg_alpha, sh_alpha = 220, 195
            offsets = ((-1, 0), (1, 0), (0, 1), (0, 2))
        elif self._state == "past":
            fg_alpha, sh_alpha = 118, 130
            offsets = ((0, 1), (0, 2))
        else:
            fg_alpha, sh_alpha = 174, 165
            offsets = ((-1, 0), (1, 0), (0, 1), (0, 2))

        sh_color = QColor(sr, sg, sb, sh_alpha) if self._transparent_mode else None
        sh_offsets = offsets if self._transparent_mode else ()

        if not self._sub_text and not self._trans_sub_text:
            if use_karaoke:
                unsung_col, sung_col = compute_karaoke_colors(
                    self._text_color_hex,
                    self._accent_hex,
                    self._transparent_mode,
                    self._karaoke_color_hex,
                )
                draw_karaoke_wrapped_text(
                    painter,
                    text_rect,
                    self._primary_text,
                    painter.font(),
                    self._karaoke_progress,
                    unsung_col,
                    sung_col,
                    shadow_color=sh_color,
                    shadow_offsets=sh_offsets,
                )
                return
            painter.setPen(QColor(sr, sg, sb, sh_alpha))
            for dx, dy in offsets:
                painter.drawText(text_rect.translated(dx, dy), flags, self._primary_text)
            painter.setPen(QColor(tr, tg, tb, fg_alpha))
            painter.drawText(text_rect, flags, self._primary_text)
            return

        # Multi-line stacked rendering (primary + optional pronunciation + optional translation)
        pri_font = QFont(painter.font())
        pri_px = pri_font.pixelSize() if pri_font.pixelSize() > 0 else int(round(self._active_font_size * s))

        blocks: list[tuple[str, str, QFont]] = [("primary", self._primary_text, pri_font)]
        if self._sub_text:
            sub_font = QFont(pri_font)
            sub_font.setWeight(QFont.Weight.Medium)
            sub_font.setPixelSize(max(10, int(round(pri_px * 0.72))))
            blocks.append(("romaji", self._sub_text, sub_font))
        if self._trans_sub_text:
            tr_font = QFont(pri_font)
            tr_font.setWeight(QFont.Weight.Normal)
            tr_font.setItalic(True)
            tr_font.setPixelSize(max(10, int(round(pri_px * 0.66))))
            blocks.append(("trans", self._trans_sub_text, tr_font))

        heights: list[int] = []
        for _kind, b_text, b_font in blocks:
            _, _, bh, _, _ = _get_shaped_text_layout(b_text, b_font, text_rect.width())
            heights.append(max(12, int(round(bh)) + 2))

        gap = 3
        total_h = sum(heights) + gap * (len(blocks) - 1)
        cur_y = text_rect.y() + max(0, (text_rect.height() - total_h) // 2)

        unsung_col, sung_col = compute_karaoke_colors(
            self._text_color_hex,
            self._accent_hex,
            self._transparent_mode,
            self._karaoke_color_hex,
        )
        sub_sh = QColor(sr, sg, sb, max(100, int(round(sh_alpha * 0.85)))) if self._transparent_mode else None
        sub_off = ((-1, 0), (1, 0), (0, 1), (0, 2)) if self._transparent_mode else ()

        for (kind, b_text, b_font), bh in zip(blocks, heights):
            b_rect = QRect(text_rect.x(), cur_y, text_rect.width(), bh)
            if kind == "primary":
                if use_karaoke:
                    draw_karaoke_wrapped_text(
                        painter, b_rect, b_text, b_font, self._karaoke_progress,
                        unsung_col, sung_col, shadow_color=sh_color, shadow_offsets=sh_offsets,
                    )
                else:
                    painter.setFont(b_font)
                    if self._transparent_mode:
                        painter.setPen(QColor(sr, sg, sb, sh_alpha))
                        for dx, dy in offsets:
                            painter.drawText(b_rect.translated(dx, dy), flags, b_text)
                    painter.setPen(QColor(tr, tg, tb, fg_alpha))
                    painter.drawText(b_rect, flags, b_text)
            elif kind == "romaji":
                if use_karaoke:
                    sub_unsung = QColor(unsung_col.red(), unsung_col.green(), unsung_col.blue(), max(80, int(unsung_col.alpha() * 0.82)))
                    sub_sung = QColor(sung_col.red(), sung_col.green(), sung_col.blue(), 235)
                    draw_karaoke_wrapped_text(
                        painter, b_rect, b_text, b_font, self._karaoke_progress,
                        sub_unsung, sub_sung, shadow_color=sub_sh, shadow_offsets=sub_off,
                    )
                else:
                    painter.setFont(b_font)
                    if self._transparent_mode:
                        painter.setPen(sub_sh)
                        for dx, dy in sub_off:
                            painter.drawText(b_rect.translated(dx, dy), flags, b_text)
                    painter.setPen(QColor(tr, tg, tb, max(90, int(round(fg_alpha * 0.80)))))
                    painter.drawText(b_rect, flags, b_text)
            else:  # translated line
                painter.setFont(b_font)
                if self._transparent_mode and sub_sh is not None:
                    painter.setPen(sub_sh)
                    for dx, dy in sub_off:
                        painter.drawText(b_rect.translated(dx, dy), flags, b_text)
                tr_alpha = max(85, int(round(fg_alpha * 0.72)))
                painter.setPen(QColor(tr, tg, tb, tr_alpha))
                painter.drawText(b_rect, flags, b_text)
            cur_y += bh + gap

    def enterEvent(self, event: QEvent) -> None:
        self._hovered = True
        self._apply_style()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self._apply_style()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.line_clicked.emit(self.time_sec)
            event.accept()
            return
        super().mousePressEvent(event)


class LyricsWidget(QWidget):
    """Displays synced auto-scrolling karaoke lyrics, plain lyrics, or empty/status text."""

    line_clicked = Signal(float)
    active_lines_changed = Signal(str, str)  # (current_line, next_line)
    search_requested = Signal()

    _PAGE_MESSAGE = 0
    _PAGE_SYNCED = 1
    _PAGE_PLAIN = 2

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._lines: list[LyricLine] = []
        self._romanized_lines: list[str] = []
        self._romanized_computed: bool = False
        self._translated_lines: list[str] = []
        self._translated_lang: str = ""
        self._translation_target: str = "off"
        self._raw_plain_lyrics: str = ""
        self._plain_lines: list[str] = []
        self._plain_active_idx: int = -1
        self._plain_auto_scroll: bool = True
        self._romanization_mode: str = "dual"
        self._line_widgets: list[LyricLineLabel] = []
        self._active_index: int = -2  # sentinel so first update always applies
        self._manual_scroll_until: float = 0.0
        self._scroll_anim: Optional[QPropertyAnimation] = None
        self._accent_hex: str = "#38BDF8"
        self._active_font_size: int = 19
        self._font_family: str = ""
        self._text_color_hex: str = "#FFFFFF"
        self._transparent_mode: bool = False
        self._ui_scale: float = 1.0
        self._karaoke_sweep: bool = True
        self._karaoke_color_hex: str = ""
        self._active_line_progress: float = 0.0

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self._stack = QStackedWidget(self)
        root_layout.addWidget(self._stack)

        # Page 0: Message / Empty / Listening state
        msg_page = QWidget(self)
        msg_layout = QVBoxLayout(msg_page)
        msg_layout.setContentsMargins(20, 24, 20, 24)
        msg_layout.addStretch(1)

        self._message_icon = QLabel(msg_page)
        self._message_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._message_icon.setVisible(False)
        self._message_icon.setStyleSheet("margin-bottom: 12px;")
        msg_layout.addWidget(self._message_icon)

        self._message_title = QLabel("Ready to spot a track", msg_page)
        self._message_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._message_title.setWordWrap(True)
        self._message_title.setStyleSheet(
            "color: rgba(248, 250, 252, 0.90); font-size: 16px; font-weight: 600;"
        )
        msg_layout.addWidget(self._message_title)

        self._message_subtitle = QLabel(
            "Press Ctrl+Alt+S or click Identify while music is playing.",
            msg_page,
        )
        self._message_subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._message_subtitle.setWordWrap(True)
        self._message_subtitle.setStyleSheet(
            "color: rgba(203, 213, 225, 0.65); font-size: 12px; margin-top: 6px;"
        )
        msg_layout.addWidget(self._message_subtitle)

        self._action_row_widget = QWidget(msg_page)
        action_row = QHBoxLayout(self._action_row_widget)
        action_row.setContentsMargins(0, 14, 0, 0)
        action_row.setSpacing(8)
        action_row.addStretch(1)

        self._msg_search_btn = QPushButton("Search Song", self._action_row_widget)
        self._msg_search_btn.setObjectName("ActionBtn")
        self._msg_search_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._msg_search_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._msg_search_btn.clicked.connect(self.search_requested.emit)
        action_row.addWidget(self._msg_search_btn)

        action_row.addStretch(1)
        self._action_row_widget.setVisible(False)
        msg_layout.addWidget(self._action_row_widget)

        msg_layout.addStretch(1)
        self._stack.addWidget(msg_page)

        # Page 1: Synced scrolling lyrics
        self._scroll_area = QScrollArea(self)
        self._scroll_area.setObjectName("LyricsScrollArea")
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.viewport().installEventFilter(self)

        self._synced_container = QWidget(self._scroll_area)
        self._synced_layout = QVBoxLayout(self._synced_container)
        self._synced_layout.setContentsMargins(12, 120, 12, 140)
        self._synced_layout.setSpacing(8)
        self._synced_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._scroll_area.setWidget(self._synced_container)
        self._stack.addWidget(self._scroll_area)

        # Page 2: Plain unsynced lyrics
        plain_page = QWidget(self)
        plain_layout = QVBoxLayout(plain_page)
        plain_layout.setContentsMargins(12, 6, 12, 6)
        plain_layout.setSpacing(6)

        plain_bar = QHBoxLayout()
        plain_bar.setContentsMargins(0, 0, 0, 0)
        plain_bar.setSpacing(6)

        self._plain_hint = QLabel("Unsynced lyrics • Estimated scroll", plain_page)
        self._plain_hint.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._plain_hint.setStyleSheet(
            "color: rgba(186, 230, 253, 0.78); font-size: 11px; font-weight: 600;"
        )
        plain_bar.addWidget(self._plain_hint, 1)

        self._plain_switch_btn = QPushButton("Switch Lyrics", plain_page)
        self._plain_switch_btn.setObjectName("HistoryMiniBtn")
        self._plain_switch_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._plain_switch_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._plain_switch_btn.setToolTip("Search for a synced version of these lyrics")
        self._plain_switch_btn.clicked.connect(self.search_requested.emit)
        plain_bar.addWidget(self._plain_switch_btn)
        plain_layout.addLayout(plain_bar)

        self._plain_edit = QPlainTextEdit(plain_page)
        self._plain_edit.setObjectName("PlainLyricsView")
        self._plain_edit.setReadOnly(True)
        self._plain_edit.setFrameShape(QFrame.Shape.NoFrame)
        self._plain_edit.verticalScrollBar().actionTriggered.connect(self._on_plain_manual_scroll)
        plain_layout.addWidget(self._plain_edit, 1)
        self._stack.addWidget(plain_page)

        self._stack.setCurrentIndex(self._PAGE_MESSAGE)

    def eventFilter(self, watched: object, event: QEvent) -> bool:
        if watched is self._scroll_area.viewport() and event.type() == QEvent.Type.Wheel:
            # Let the user browse freely for a few seconds before resuming auto-scroll
            self._manual_scroll_until = time.monotonic() + 3.0
            if self._scroll_anim and self._scroll_anim.state() == QPropertyAnimation.State.Running:
                self._scroll_anim.stop()
        return super().eventFilter(watched, event)

    @property
    def has_synced_lyrics(self) -> bool:
        return bool(self._lines)

    @property
    def has_plain_lyrics(self) -> bool:
        return self._stack.currentIndex() == self._PAGE_PLAIN and bool(self._plain_lines)

    def _on_plain_manual_scroll(self, _action: int = 0) -> None:
        self._manual_scroll_until = time.monotonic() + 4.5

    def set_plain_auto_scroll(self, enabled: bool) -> None:
        self._plain_auto_scroll = bool(enabled)
        self._update_plain_hint_text()

    def _update_plain_hint_text(self, has_duration: bool = True) -> None:
        if self._plain_auto_scroll and has_duration:
            self._plain_hint.setText("Unsynced lyrics • Estimated auto-scroll")
        else:
            self._plain_hint.setText("Unsynced lyrics • Scroll manually")

    def get_plain_text(self) -> str:
        """Return full lyrics text (respecting active pronunciation mode) for clipboard copying."""
        if self._lines:
            out: list[str] = []
            for idx, line in enumerate(self._lines):
                orig = line.text.strip()
                if not orig:
                    continue
                rom = (
                    self._romanized_lines[idx]
                    if idx < len(self._romanized_lines)
                    else ""
                )
                tr = (
                    self._translated_lines[idx]
                    if self._translation_target != "off" and idx < len(self._translated_lines)
                    else ""
                )
                if self._romanization_mode == "replace" and rom:
                    out.append(rom)
                elif self._romanization_mode == "dual" and rom:
                    out.append(orig)
                    out.append(f"  {rom}")
                else:
                    out.append(orig)
                if tr and tr.lower() != orig.lower():
                    out.append(f"  ({tr})")
            return "\n".join(out)
        if self._stack.currentIndex() == self._PAGE_PLAIN:
            return self._plain_edit.toPlainText().strip()
        return ""

    def get_last_line_time(self) -> Optional[float]:
        """Return timestamp of the final synced lyric line, if any."""
        if not self._lines:
            return None
        return self._lines[-1].time_sec

    def set_message_icon(self, pixmap: Optional[QPixmap]) -> None:
        """Display the LyricsLarper mascot above ready/listening messages."""
        if pixmap is not None and not pixmap.isNull():
            self._message_icon.setPixmap(pixmap)
            self._message_icon.setVisible(True)
        else:
            self._message_icon.clear()
            self._message_icon.setVisible(False)

    def show_message(
        self,
        title: str,
        subtitle: str = "",
        show_search: bool = False,
    ) -> None:
        self._clear_synced_widgets()
        self._lines = []
        self._active_index = -2
        self._message_title.setText(title)
        self._message_subtitle.setText(subtitle)
        self._message_subtitle.setVisible(bool(subtitle))
        self._msg_search_btn.setVisible(show_search)
        self._action_row_widget.setVisible(show_search)
        self._stack.setCurrentIndex(self._PAGE_MESSAGE)
        self.active_lines_changed.emit(title, subtitle)

    def set_theme_style(
        self,
        accent_hex: str,
        active_font_size: int,
        font_family: str = "",
        text_color_hex: str = "#FFFFFF",
        transparent_mode: bool = False,
        ui_scale: float = 1.0,
        karaoke_sweep: bool = True,
        karaoke_color_hex: str = "",
    ) -> None:
        self._accent_hex = accent_hex
        self._active_font_size = max(15, min(26, int(active_font_size)))
        self._font_family = normalize_font_family(font_family)
        self._text_color_hex = normalize_hex_color(text_color_hex, "#FFFFFF")
        self._transparent_mode = bool(transparent_mode)
        self._ui_scale = max(1.0, min(1.6, float(ui_scale)))
        self._karaoke_sweep = bool(karaoke_sweep)
        self._karaoke_color_hex = normalize_optional_hex_color(karaoke_color_hex)

        tr, tg, tb = hex_to_rgb(self._text_color_hex)
        shadow_rgb = _shadow_rgb_for_text(tr, tg, tb)
        s = self._ui_scale

        self._message_title.setStyleSheet(
            f"color: rgba(248, 250, 252, 0.90); font-size: {int(round(16 * s))}px; font-weight: 600;"
        )
        self._message_subtitle.setStyleSheet(
            f"color: rgba(203, 213, 225, 0.65); font-size: {int(round(12 * s))}px; margin-top: 6px;"
        )
        self._synced_layout.setSpacing(int(round(8 * s)))

        self._scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            if self._transparent_mode
            else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        _apply_text_shadow(
            self._plain_edit, self._transparent_mode, blur=9.0, alpha=225, shadow_rgb=shadow_rgb
        )
        _apply_text_shadow(self._message_title, self._transparent_mode, blur=10.0, alpha=230)
        _apply_text_shadow(self._message_subtitle, self._transparent_mode, blur=8.0, alpha=215)

        for widget in self._line_widgets:
            widget.set_theme_style(
                self._accent_hex,
                self._active_font_size,
                font_family=self._font_family,
                text_color_hex=self._text_color_hex,
                transparent_mode=self._transparent_mode,
                ui_scale=self._ui_scale,
                karaoke_sweep=self._karaoke_sweep,
                karaoke_color_hex=self._karaoke_color_hex,
            )
        if self._line_widgets:
            QTimer.singleShot(20, self._scroll_active_to_center)

    def get_synced_line_texts(self) -> list[str]:
        return [ln.text for ln in self._lines]

    def set_translation_target(self, target_lang: str) -> bool:
        """Update target language; returns True if an async translation fetch is needed."""
        norm = normalize_translation_target(target_lang)
        self._translation_target = norm
        if norm == "off":
            for widget in self._line_widgets:
                widget.set_translation("")
            if self._line_widgets:
                QTimer.singleShot(20, self._scroll_active_to_center)
            return False
        if not self._lines:
            return False
        if self._translated_lang == norm and len(self._translated_lines) == len(self._lines):
            for idx, widget in enumerate(self._line_widgets):
                widget.set_translation(self._translated_lines[idx])
            QTimer.singleShot(20, self._scroll_active_to_center)
            return False
        return True

    def apply_translated_lines(self, target_lang: str, translated: list[str]) -> None:
        """Apply asynchronously fetched translated lines if they match the active song & target."""
        norm = normalize_translation_target(target_lang)
        if norm != self._translation_target or len(translated) != len(self._lines):
            return
        self._translated_lang = norm
        self._translated_lines = list(translated)
        for idx, widget in enumerate(self._line_widgets):
            widget.set_translation(self._translated_lines[idx])
        if self._line_widgets:
            QTimer.singleShot(20, self._scroll_active_to_center)

    def set_romanization_mode(self, mode: str) -> None:
        norm = normalize_romanization_mode(mode)
        if norm == self._romanization_mode:
            return
        self._romanization_mode = norm

        if self._lines:
            if norm != "off" and not self._romanized_computed:
                self._romanized_lines = romanize_lines([ln.text for ln in self._lines])
                self._romanized_computed = True
            for idx, widget in enumerate(self._line_widgets):
                rom = self._romanized_lines[idx] if idx < len(self._romanized_lines) else ""
                widget.set_romanization(rom, norm)
            cur_text, nxt_text = self.get_overlay_lines()
            self.active_lines_changed.emit(cur_text, nxt_text)
            QTimer.singleShot(20, self._scroll_active_to_center)
        elif self._stack.currentIndex() == self._PAGE_PLAIN and self._raw_plain_lyrics:
            self._render_plain_lyrics()

    def _render_plain_lyrics(self) -> None:
        raw_lines = self._raw_plain_lyrics.splitlines()
        if self._romanization_mode == "off":
            display = self._raw_plain_lyrics
        else:
            roms = romanize_lines(raw_lines)
            out: list[str] = []
            for orig, rom in zip(raw_lines, roms):
                if not rom:
                    out.append(orig)
                elif self._romanization_mode == "replace":
                    out.append(rom)
                else:
                    out.append(orig)
                    out.append(f"  {rom}")
            display = "\n".join(out)
        self._plain_edit.setPlainText(display)
        self._plain_lines = [ln.strip() for ln in display.splitlines() if ln.strip()]

    def set_lyrics(self, result: LyricsResult) -> None:
        self._clear_synced_widgets()
        self._lines = []
        self._romanized_lines = []
        self._romanized_computed = False
        self._translated_lines = []
        self._translated_lang = ""
        self._raw_plain_lyrics = ""
        self._plain_lines = []
        self._plain_active_idx = -1
        self._active_index = -2
        self._manual_scroll_until = 0.0

        if result.is_synced:
            self._lines = list(result.synced_lines)
            if (
                result.romanized_lines is not None
                and len(result.romanized_lines) == len(self._lines)
            ):
                self._romanized_lines = list(result.romanized_lines)
                self._romanized_computed = True
            elif self._romanization_mode != "off":
                self._romanized_lines = romanize_lines([ln.text for ln in self._lines])
                self._romanized_computed = True

            if (
                self._translation_target != "off"
                and result.translated_lines is not None
                and result.translated_lang == self._translation_target
                and len(result.translated_lines) == len(self._lines)
            ):
                self._translated_lines = list(result.translated_lines)
                self._translated_lang = result.translated_lang

            for idx, line in enumerate(self._lines):
                rom = self._romanized_lines[idx] if idx < len(self._romanized_lines) else ""
                tr = (
                    self._translated_lines[idx]
                    if self._translation_target != "off" and idx < len(self._translated_lines)
                    else ""
                )
                label = LyricLineLabel(
                    line,
                    self._synced_container,
                    accent_hex=self._accent_hex,
                    active_font_size=self._active_font_size,
                    font_family=self._font_family,
                    text_color_hex=self._text_color_hex,
                    transparent_mode=self._transparent_mode,
                    ui_scale=self._ui_scale,
                    romanized_text=rom,
                    romanization_mode=self._romanization_mode,
                    translated_text=tr,
                    karaoke_sweep=self._karaoke_sweep,
                    karaoke_color_hex=self._karaoke_color_hex,
                )
                label.line_clicked.connect(self._on_line_clicked)
                self._synced_layout.addWidget(label)
                self._line_widgets.append(label)

            self._stack.setCurrentIndex(self._PAGE_SYNCED)
            # Scroll to top initially; update_time will immediately center the active line
            self._scroll_area.verticalScrollBar().setValue(0)
            self.update_time(-1.0, force=True)
            return

        if result.instrumental:
            self.show_message(
                "Instrumental Track",
                "No vocal lyrics for this version. Click Switch Lyrics if you want to load a vocal release.",
                show_search=True,
            )
            return

        if result.plain_lyrics.strip():
            self._raw_plain_lyrics = result.plain_lyrics.strip()
            self._render_plain_lyrics()
            self._update_plain_hint_text(has_duration=bool(result.duration_sec))
            self._plain_edit.verticalScrollBar().setValue(0)
            self._plain_active_idx = 0 if self._plain_lines else -1
            self._stack.setCurrentIndex(self._PAGE_PLAIN)
            first = self._plain_lines[0] if self._plain_lines else "Unsynced lyrics loaded"
            second = self._plain_lines[1] if len(self._plain_lines) > 1 else ""
            self.active_lines_changed.emit(first, second)
            return

        self.show_message(
            "Lyrics not found",
            "Track was identified, but no lyrics matched automatically. Try searching another title or version.",
            show_search=True,
        )

    @property
    def active_line_progress(self) -> float:
        return self._active_line_progress

    def update_time(self, current_time: float, force: bool = False) -> None:
        """Highlight the active lyric line for ``current_time``, update karaoke fill, and center it."""
        if not self._lines:
            self._active_line_progress = 0.0
            return

        new_idx = find_active_line_index(self._lines, current_time)
        prog = compute_line_karaoke_progress(self._lines, new_idx, current_time)
        self._active_line_progress = prog

        if not force and new_idx == self._active_index:
            if 0 <= new_idx < len(self._line_widgets):
                self._line_widgets[new_idx].set_karaoke_progress(prog)
            return

        prev_idx = self._active_index
        self._active_index = new_idx
        n_widgets = len(self._line_widgets)

        # O(1) fast path for normal sequential line advance (only 2–3 widgets change state)
        if not force and prev_idx >= -1 and new_idx == prev_idx + 1:
            if 0 <= prev_idx < n_widgets:
                self._line_widgets[prev_idx].set_visual_state("past")
            if 0 <= new_idx < n_widgets:
                self._line_widgets[new_idx].set_visual_state("active")
                self._line_widgets[new_idx].set_karaoke_progress(prog)
            if 0 <= new_idx + 1 < n_widgets:
                self._line_widgets[new_idx + 1].set_visual_state("next")
        else:
            for idx, widget in enumerate(self._line_widgets):
                if idx == new_idx:
                    widget.set_visual_state("active")
                    widget.set_karaoke_progress(prog)
                elif idx == new_idx + 1:
                    widget.set_visual_state("next")
                elif idx < new_idx:
                    widget.set_visual_state("past")
                else:
                    widget.set_visual_state("upcoming")

        current_text, next_text = self.get_overlay_lines()
        self.active_lines_changed.emit(current_text, next_text)

        if time.monotonic() >= self._manual_scroll_until:
            # Wait a tick after style change so geometry reflects the larger active font
            QTimer.singleShot(15, self._scroll_active_to_center)

    def _overlay_line_at(self, idx: int) -> str:
        if (
            self._romanization_mode in ("dual", "replace")
            and 0 <= idx < len(self._romanized_lines)
            and self._romanized_lines[idx]
        ):
            return self._romanized_lines[idx]
        return self._lines[idx].text or "♪"

    def update_plain_progress(
        self,
        current_time: float,
        duration_sec: Optional[float],
    ) -> bool:
        """Gently pace plain (unsynced) lyrics by track progress when enabled.

        Returns True when the estimated overlay lines changed.
        """
        if not self.has_plain_lyrics or not self._plain_auto_scroll:
            return False
        if duration_sec is None or duration_sec < 10.0:
            self._update_plain_hint_text(has_duration=False)
            return False

        self._update_plain_hint_text(has_duration=True)
        span = max(1.0, float(duration_sec) - 10.0)
        frac = max(0.0, min(1.0, (float(current_time) - 4.0) / span))

        sb = self._plain_edit.verticalScrollBar()
        if sb.maximum() > 0 and time.monotonic() >= self._manual_scroll_until:
            target_val = int(round(frac * sb.maximum()))
            if abs(target_val - sb.value()) >= 2:
                sb.setValue(target_val)

        n = len(self._plain_lines)
        est_idx = min(n - 1, max(0, int(frac * n)))
        if est_idx != self._plain_active_idx:
            self._plain_active_idx = est_idx
            cur = self._plain_lines[est_idx]
            nxt = self._plain_lines[est_idx + 1] if est_idx + 1 < n else ""
            self.active_lines_changed.emit(cur, nxt)
            return True
        return False

    def get_overlay_lines(self) -> tuple[str, str]:
        """Return (current_line, next_line) for the compact 2-line gaming Overlay Mode."""
        if not self._lines:
            if self._plain_lines:
                idx = max(0, min(len(self._plain_lines) - 1, self._plain_active_idx))
                cur = self._plain_lines[idx]
                nxt = self._plain_lines[idx + 1] if idx + 1 < len(self._plain_lines) else ""
                return (cur, nxt)
            return ("", "")
        if self._active_index < 0:
            first = self._overlay_line_at(0)
            return ("♪  •  •  •", first)
        current = self._overlay_line_at(self._active_index) or "♪  •  •  •"
        if self._active_index + 1 < len(self._lines):
            nxt = self._overlay_line_at(self._active_index + 1)
        else:
            nxt = ""
        return (current, nxt)

    def force_recenter(self) -> None:
        self._manual_scroll_until = 0.0
        QTimer.singleShot(15, self._scroll_active_to_center)

    def _on_line_clicked(self, target_time: float) -> None:
        self._manual_scroll_until = 0.0
        self.line_clicked.emit(target_time)

    def _scroll_active_to_center(self) -> None:
        if not self._line_widgets:
            return

        target_idx = self._active_index if self._active_index >= 0 else 0
        if target_idx >= len(self._line_widgets):
            return

        target_widget = self._line_widgets[target_idx]
        viewport_h = self._scroll_area.viewport().height()
        if viewport_h <= 0:
            return

        widget_center_y = target_widget.y() + (target_widget.height() // 2)
        desired_scroll = widget_center_y - (viewport_h // 2)

        bar = self._scroll_area.verticalScrollBar()
        clamped_target = max(bar.minimum(), min(bar.maximum(), desired_scroll))

        if abs(bar.value() - clamped_target) <= 2:
            return

        if self._scroll_anim is not None:
            self._scroll_anim.stop()

        anim = QPropertyAnimation(bar, b"value", self)
        anim.setDuration(320)
        anim.setStartValue(bar.value())
        anim.setEndValue(clamped_target)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._scroll_anim = anim
        anim.start()

    def _clear_synced_widgets(self) -> None:
        if self._scroll_anim is not None:
            self._scroll_anim.stop()
            self._scroll_anim = None
        for w in self._line_widgets:
            self._synced_layout.removeWidget(w)
            w.deleteLater()
        self._line_widgets.clear()
