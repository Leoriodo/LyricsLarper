"""Live Appearance Customization panel (presets, accent, transparent mode, lyrics font & color)."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPainter
from PySide6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ..theme import (
    ACCENT_SWATCHES,
    KARAOKE_COLOR_SWATCHES,
    LYRIC_COLOR_SWATCHES,
    THEME_PRESETS,
    ThemeConfig,
    hex_to_rgb,
    normalize_font_family,
)
from .controls import IgnoreWheelFilter, SettingsCard, SettingToggleRow
from .lyrics_widget import compute_karaoke_colors, draw_karaoke_wrapped_text


class _LyricsPreviewBanner(QWidget):
    """Live typography preview showing the chosen font, color, size, and Karaoke Progress Fill."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._text = "♪ Singing along in real time ♪"
        self._font_family = ""
        self._text_color = "#FFFFFF"
        self._accent_color = "#38BDF8"
        self._karaoke_color = ""
        self._font_px = 19
        self._karaoke_sweep = True
        self.setMinimumHeight(44)

    def set_preview_style(
        self,
        font_family: str,
        text_color: str,
        accent_color: str,
        font_px: int,
        karaoke_sweep: bool,
        karaoke_color: str = "",
    ) -> None:
        self._font_family = font_family
        self._text_color = text_color
        self._accent_color = accent_color
        self._karaoke_color = karaoke_color
        self._font_px = max(14, min(32, int(font_px)))
        self._karaoke_sweep = bool(karaoke_sweep)
        self.setFixedHeight(max(44, self._font_px + 26))
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 56))
        painter.drawRoundedRect(self.rect(), 11, 11)

        font = QFont(self._font_family) if self._font_family else QFont(self.font())
        font.setWeight(QFont.Weight.Bold)
        font.setPixelSize(self._font_px)
        painter.setFont(font)

        inner = QRect(12, 4, max(20, self.width() - 24), max(20, self.height() - 8))
        if self._karaoke_sweep:
            unsung, sung = compute_karaoke_colors(
                self._text_color, self._accent_color, False, self._karaoke_color
            )
            draw_karaoke_wrapped_text(painter, inner, self._text, font, 0.62, unsung, sung)
        else:
            r, g, b = hex_to_rgb(self._text_color)
            painter.setPen(QColor(r, g, b, 250))
            painter.drawText(
                inner,
                int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                self._text,
            )

_CURATED_LYRIC_FONTS: tuple[str, ...] = (
    "Segoe UI",
    "Segoe UI Variable Display",
    "Inter",
    "Montserrat",
    "Poppins",
    "Roboto",
    "Bahnschrift",
    "Calibri",
    "Candara",
    "Trebuchet MS",
    "Verdana",
    "Arial",
    "Georgia",
    "Cambria",
    "Garamond",
    "Times New Roman",
    "Cascadia Code",
    "Consolas",
    "Courier New",
    "Comic Sans MS",
    "Impact",
)


class ThemePanel(QWidget):
    """Interactive Appearance customization panel grouped into clean frosted cards."""

    theme_changed = Signal(object)  # ThemeConfig
    back_requested = Signal()
    switch_to_settings = Signal()

    def __init__(
        self,
        initial_config: ThemeConfig,
        parent: Optional[QWidget] = None,
        embedded: bool = False,
    ) -> None:
        super().__init__(parent)
        self._config = initial_config.normalized()
        self._no_wheel_filter = IgnoreWheelFilter(self)
        self._preset_buttons: dict[str, QPushButton] = {}
        self._swatch_buttons: dict[str, QPushButton] = {}
        self._lyric_color_buttons: dict[str, QPushButton] = {}
        self._karaoke_color_buttons: dict[str, QPushButton] = {}
        self._fonts_populated: bool = False
        self._ui_scale: float = 1.0

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0 if embedded else 2, 0, 0 if embedded else 2)
        root.setSpacing(8)

        if not embedded:
            header = QHBoxLayout()
            header.setContentsMargins(0, 0, 0, 0)
            header.setSpacing(6)

            heading = QLabel("Appearance", self)
            heading.setObjectName("PanelHeading")
            header.addWidget(heading)

            gen_btn = QPushButton("General Settings", self)
            gen_btn.setObjectName("HistoryMiniBtn")
            gen_btn.clicked.connect(self.switch_to_settings.emit)
            header.addWidget(gen_btn)

            header.addStretch(1)

            reset_btn = QPushButton("Reset", self)
            reset_btn.setObjectName("ActionBtn")
            reset_btn.clicked.connect(self.reset_defaults)
            header.addWidget(reset_btn)

            back_btn = QPushButton("Done", self)
            back_btn.setObjectName("ActionBtn")
            back_btn.clicked.connect(self.back_requested.emit)
            header.addWidget(back_btn)

            root.addLayout(header)

        # Scrollable settings body
        scroll = QScrollArea(self)
        scroll.setObjectName("LyricsScrollArea")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body = QWidget(scroll)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 2, 4, 8)
        layout.setSpacing(10)

        # ---- Card 1: Window Style & Backdrop ----
        style_card = SettingsCard("Window Style", parent=body)
        sc = style_card.body_layout

        self._transparent_cb = SettingToggleRow(
            "Lyrics-Only Transparent Mode",
            "Floating lyrics with no background — hover to show controls",
            checked=self._config.lyrics_only_transparent,
            parent=style_card,
        )
        self._transparent_cb.toggled.connect(self._on_transparent_toggled)
        sc.addWidget(self._transparent_cb)

        # Compact 3x2 Theme Presets grid
        preset_lbl = QLabel("Theme Preset", style_card)
        preset_lbl.setObjectName("SettingSectionLabel")
        sc.addWidget(preset_lbl)

        preset_grid = QGridLayout()
        preset_grid.setSpacing(6)
        for idx, (key, preset) in enumerate(THEME_PRESETS.items()):
            short_name = preset.name.split()[0]
            btn = QPushButton(short_name, style_card)
            btn.setObjectName("PresetCardBtn")
            btn.setCheckable(True)
            btn.setToolTip(preset.name)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            pr, pg, pb = preset.primary_rgb
            sr, sg, sb = preset.secondary_rgb
            btn.setStyleSheet(
                f"""
                QPushButton#PresetCardBtn {{
                    background: qlineargradient(
                        x1:0, y1:0, x2:1, y2:1,
                        stop:0 rgba({pr}, {pg}, {pb}, 0.88),
                        stop:1 rgba({sr}, {sg}, {sb}, 0.88)
                    );
                    border: 1px solid rgba(255, 255, 255, 0.14);
                    border-radius: 10px;
                    padding: 7px 10px;
                    color: #FFFFFF;
                    font-size: 11px;
                    font-weight: 600;
                    text-align: center;
                }}
                QPushButton#PresetCardBtn:hover {{
                    border-color: rgba(255, 255, 255, 0.42);
                }}
                QPushButton#PresetCardBtn:checked {{
                    border: 2px solid {preset.accent_hex};
                }}
                """
            )
            btn.clicked.connect(lambda _checked, k=key: self._select_preset(k))
            self._preset_buttons[key] = btn
            preset_grid.addWidget(btn, idx // 3, idx % 3)
        sc.addLayout(preset_grid)

        # Accent color swatches + custom picker
        accent_lbl = QLabel("Accent Color", style_card)
        accent_lbl.setObjectName("SettingSectionLabel")
        sc.addWidget(accent_lbl)

        swatch_row = QHBoxLayout()
        swatch_row.setContentsMargins(0, 0, 0, 0)
        swatch_row.setSpacing(6)

        for hex_color in ACCENT_SWATCHES:
            sw = QPushButton("", style_card)
            sw.setFixedSize(22, 22)
            sw.setCheckable(True)
            sw.setCursor(Qt.CursorShape.PointingHandCursor)
            sw.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            sw.setToolTip(hex_color)
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.18);
                    border-radius: 11px;
                }}
                QPushButton:hover {{
                    border-color: #FFFFFF;
                }}
                QPushButton:checked {{
                    border: 2px solid #FFFFFF;
                }}
                """
            )
            sw.clicked.connect(lambda _checked, c=hex_color: self._select_accent(c))
            self._swatch_buttons[hex_color.upper()] = sw
            swatch_row.addWidget(sw)

        swatch_row.addStretch(1)

        self._custom_color_btn = QPushButton("Custom", style_card)
        self._custom_color_btn.setObjectName("HistoryMiniBtn")
        self._custom_color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._custom_color_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._custom_color_btn.clicked.connect(self._pick_custom_color)
        swatch_row.addWidget(self._custom_color_btn)
        sc.addLayout(swatch_row)

        # Glass backdrop options (auto-tucked away when Lyrics-Only Transparent Mode is ON)
        self._backdrop_opts = QWidget(style_card)
        bo_layout = QVBoxLayout(self._backdrop_opts)
        bo_layout.setContentsMargins(0, 2, 0, 0)
        bo_layout.setSpacing(8)

        self._dynamic_tint_cb = SettingToggleRow(
            "Cover Art Ambient Glow",
            "Tint the glass backdrop from the current track's album art",
            checked=self._config.dynamic_cover_tint,
            parent=self._backdrop_opts,
        )
        self._dynamic_tint_cb.toggled.connect(self._on_dynamic_tint_toggled)
        bo_layout.addWidget(self._dynamic_tint_cb)

        op_header = QHBoxLayout()
        op_lbl = QLabel("Window Opacity", self._backdrop_opts)
        op_lbl.setObjectName("SettingSectionLabel")
        op_header.addWidget(op_lbl)
        op_header.addStretch(1)
        self._opacity_value_lbl = QLabel("90%", self._backdrop_opts)
        self._opacity_value_lbl.setObjectName("SettingValueLabel")
        op_header.addWidget(self._opacity_value_lbl)
        bo_layout.addLayout(op_header)

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal, self._backdrop_opts)
        self._opacity_slider.setRange(55, 100)
        self._opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self._opacity_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._opacity_slider.installEventFilter(self._no_wheel_filter)
        bo_layout.addWidget(self._opacity_slider)

        sc.addWidget(self._backdrop_opts)
        layout.addWidget(style_card)

        # ---- Card 2: Lyrics Typography ----
        typo_card = SettingsCard("Lyrics Typography", parent=body)
        tc = typo_card.body_layout

        self._font_preview_lbl = _LyricsPreviewBanner(typo_card)
        tc.addWidget(self._font_preview_lbl)

        self._karaoke_sweep_cb = SettingToggleRow(
            "Karaoke Progress Fill",
            "Highlight lyrics left-to-right as each line is sung",
            checked=self._config.karaoke_sweep,
            parent=typo_card,
        )
        self._karaoke_sweep_cb.toggled.connect(self._on_karaoke_sweep_toggled)
        tc.addWidget(self._karaoke_sweep_cb)

        self._karaoke_color_box = QWidget(typo_card)
        kc_box_layout = QVBoxLayout(self._karaoke_color_box)
        kc_box_layout.setContentsMargins(0, 0, 0, 0)
        kc_box_layout.setSpacing(6)

        kc_lbl = QLabel("Karaoke Highlight Color", self._karaoke_color_box)
        kc_lbl.setObjectName("SettingSectionLabel")
        kc_box_layout.addWidget(kc_lbl)

        kc_row = QHBoxLayout()
        kc_row.setContentsMargins(0, 0, 0, 0)
        kc_row.setSpacing(6)

        self._karaoke_auto_btn = QPushButton("Auto", self._karaoke_color_box)
        self._karaoke_auto_btn.setObjectName("HistoryMiniBtn")
        self._karaoke_auto_btn.setCheckable(True)
        self._karaoke_auto_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._karaoke_auto_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._karaoke_auto_btn.setToolTip("Match the active theme accent color")
        self._karaoke_auto_btn.clicked.connect(lambda: self._select_karaoke_color(""))
        kc_row.addWidget(self._karaoke_auto_btn)

        for hex_color in KARAOKE_COLOR_SWATCHES:
            sw = QPushButton("", self._karaoke_color_box)
            sw.setFixedSize(22, 22)
            sw.setCheckable(True)
            sw.setCursor(Qt.CursorShape.PointingHandCursor)
            sw.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            sw.setToolTip(hex_color)
            checked_border = "#38BDF8" if hex_color.upper() == "#FFFFFF" else "#FFFFFF"
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.24);
                    border-radius: 11px;
                }}
                QPushButton:hover {{
                    border-color: {checked_border};
                }}
                QPushButton:checked {{
                    border: 2px solid {checked_border};
                }}
                """
            )
            sw.clicked.connect(lambda _checked, c=hex_color: self._select_karaoke_color(c))
            self._karaoke_color_buttons[hex_color.upper()] = sw
            kc_row.addWidget(sw)

        kc_row.addStretch(1)

        self._custom_karaoke_color_btn = QPushButton("Custom", self._karaoke_color_box)
        self._custom_karaoke_color_btn.setObjectName("HistoryMiniBtn")
        self._custom_karaoke_color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._custom_karaoke_color_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._custom_karaoke_color_btn.clicked.connect(self._pick_custom_karaoke_color)
        kc_row.addWidget(self._custom_karaoke_color_btn)
        kc_box_layout.addLayout(kc_row)
        tc.addWidget(self._karaoke_color_box)

        ff_lbl = QLabel("Font Family", typo_card)
        ff_lbl.setObjectName("SettingSectionLabel")
        tc.addWidget(ff_lbl)

        self._font_combo = QComboBox(typo_card)
        self._font_combo.setObjectName("SettingsCombo")
        self._font_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._font_combo.installEventFilter(self._no_wheel_filter)
        self._font_combo.addItem("Default (Segoe UI)", "")
        self._font_combo.currentIndexChanged.connect(self._on_font_family_changed)
        tc.addWidget(self._font_combo)

        fc_lbl = QLabel("Font Color", typo_card)
        fc_lbl.setObjectName("SettingSectionLabel")
        tc.addWidget(fc_lbl)

        lyric_color_row = QHBoxLayout()
        lyric_color_row.setContentsMargins(0, 0, 0, 0)
        lyric_color_row.setSpacing(6)

        for hex_color in LYRIC_COLOR_SWATCHES:
            sw = QPushButton("", typo_card)
            sw.setFixedSize(22, 22)
            sw.setCheckable(True)
            sw.setCursor(Qt.CursorShape.PointingHandCursor)
            sw.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            sw.setToolTip(hex_color)
            checked_border = "#38BDF8" if hex_color.upper() == "#FFFFFF" else "#FFFFFF"
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.24);
                    border-radius: 11px;
                }}
                QPushButton:hover {{
                    border-color: {checked_border};
                }}
                QPushButton:checked {{
                    border: 2px solid {checked_border};
                }}
                """
            )
            sw.clicked.connect(lambda _checked, c=hex_color: self._select_lyric_color(c))
            self._lyric_color_buttons[hex_color.upper()] = sw
            lyric_color_row.addWidget(sw)

        lyric_color_row.addStretch(1)

        self._custom_lyric_color_btn = QPushButton("Custom", typo_card)
        self._custom_lyric_color_btn.setObjectName("HistoryMiniBtn")
        self._custom_lyric_color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._custom_lyric_color_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._custom_lyric_color_btn.clicked.connect(self._pick_custom_lyric_color)
        lyric_color_row.addWidget(self._custom_lyric_color_btn)
        tc.addLayout(lyric_color_row)

        fs_header = QHBoxLayout()
        fs_lbl = QLabel("Font Size", typo_card)
        fs_lbl.setObjectName("SettingSectionLabel")
        fs_header.addWidget(fs_lbl)
        fs_header.addStretch(1)
        self._font_value_lbl = QLabel("19px", typo_card)
        self._font_value_lbl.setObjectName("SettingValueLabel")
        fs_header.addWidget(self._font_value_lbl)
        tc.addLayout(fs_header)

        self._font_slider = QSlider(Qt.Orientation.Horizontal, typo_card)
        self._font_slider.setRange(15, 26)
        self._font_slider.valueChanged.connect(self._on_font_size_changed)
        self._font_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._font_slider.installEventFilter(self._no_wheel_filter)
        tc.addWidget(self._font_slider)

        layout.addWidget(typo_card)
        layout.addStretch(1)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self.set_config(self._config)

    def set_accent_color(self, hex_color: str) -> None:
        self._transparent_cb.set_accent_color(hex_color)
        self._dynamic_tint_cb.set_accent_color(hex_color)
        self._karaoke_sweep_cb.set_accent_color(hex_color)

    def set_ui_scale(self, scale: float) -> None:
        s = max(1.0, min(1.6, float(scale)))
        if abs(s - self._ui_scale) < 0.005:
            return
        self._ui_scale = s
        self._transparent_cb.set_ui_scale(s)
        self._dynamic_tint_cb.set_ui_scale(s)
        self._karaoke_sweep_cb.set_ui_scale(s)

        preset_px = int(round(11 * s))
        preset_py = int(round(7 * s))
        preset_px_h = int(round(10 * s))
        for key, btn in self._preset_buttons.items():
            preset = THEME_PRESETS[key]
            pr, pg, pb = preset.primary_rgb
            sr, sg, sb = preset.secondary_rgb
            btn.setStyleSheet(
                f"""
                QPushButton#PresetCardBtn {{
                    background: qlineargradient(
                        x1:0, y1:0, x2:1, y2:1,
                        stop:0 rgba({pr}, {pg}, {pb}, 0.88),
                        stop:1 rgba({sr}, {sg}, {sb}, 0.88)
                    );
                    border: 1px solid rgba(255, 255, 255, 0.14);
                    border-radius: 10px;
                    padding: {preset_py}px {preset_px_h}px;
                    color: #FFFFFF;
                    font-size: {preset_px}px;
                    font-weight: 600;
                    text-align: center;
                }}
                QPushButton#PresetCardBtn:hover {{
                    border-color: rgba(255, 255, 255, 0.42);
                }}
                QPushButton#PresetCardBtn:checked {{
                    border: 2px solid {preset.accent_hex};
                }}
                """
            )

        sw_sz = int(round(22 * (1.0 + (s - 1.0) * 0.6)))
        sw_rad = sw_sz // 2
        for hex_color, sw in self._swatch_buttons.items():
            sw.setFixedSize(sw_sz, sw_sz)
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.18);
                    border-radius: {sw_rad}px;
                }}
                QPushButton:hover {{
                    border-color: #FFFFFF;
                }}
                QPushButton:checked {{
                    border: 2px solid #FFFFFF;
                }}
                """
            )
        for hex_color, sw in self._lyric_color_buttons.items():
            checked_border = "#38BDF8" if hex_color.upper() == "#FFFFFF" else "#FFFFFF"
            sw.setFixedSize(sw_sz, sw_sz)
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.24);
                    border-radius: {sw_rad}px;
                }}
                QPushButton:hover {{
                    border-color: {checked_border};
                }}
                QPushButton:checked {{
                    border: 2px solid {checked_border};
                }}
                """
            )
        for hex_color, sw in self._karaoke_color_buttons.items():
            checked_border = "#38BDF8" if hex_color.upper() == "#FFFFFF" else "#FFFFFF"
            sw.setFixedSize(sw_sz, sw_sz)
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.24);
                    border-radius: {sw_rad}px;
                }}
                QPushButton:hover {{
                    border-color: {checked_border};
                }}
                QPushButton:checked {{
                    border: 2px solid {checked_border};
                }}
                """
            )
        self._update_font_preview()

    def set_config(self, config: ThemeConfig) -> None:
        self._config = config.normalized()
        self.set_accent_color(self._config.accent_color)

        for key, btn in self._preset_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == self._config.preset)
            btn.blockSignals(False)

        active_hex = self._config.accent_color.upper()
        for hex_color, sw in self._swatch_buttons.items():
            sw.blockSignals(True)
            sw.setChecked(hex_color == active_hex)
            sw.blockSignals(False)

        self._transparent_cb.blockSignals(True)
        self._transparent_cb.setChecked(self._config.lyrics_only_transparent)
        self._transparent_cb.blockSignals(False)
        self._backdrop_opts.setVisible(not self._config.lyrics_only_transparent)

        self._dynamic_tint_cb.blockSignals(True)
        self._dynamic_tint_cb.setChecked(self._config.dynamic_cover_tint)
        self._dynamic_tint_cb.blockSignals(False)

        self._karaoke_sweep_cb.blockSignals(True)
        self._karaoke_sweep_cb.setChecked(self._config.karaoke_sweep)
        self._karaoke_sweep_cb.blockSignals(False)
        self._karaoke_color_box.setVisible(self._config.karaoke_sweep)

        active_k_hex = self._config.karaoke_color.upper()
        self._karaoke_auto_btn.blockSignals(True)
        self._karaoke_auto_btn.setChecked(not active_k_hex)
        self._karaoke_auto_btn.blockSignals(False)
        for hex_color, sw in self._karaoke_color_buttons.items():
            sw.blockSignals(True)
            sw.setChecked(hex_color == active_k_hex)
            sw.blockSignals(False)

        self._opacity_slider.blockSignals(True)
        self._opacity_slider.setValue(self._config.background_opacity)
        self._opacity_slider.blockSignals(False)
        self._opacity_value_lbl.setText(f"{self._config.background_opacity}%")

        self._font_combo.blockSignals(True)
        target_family = self._config.lyric_font_family
        idx = self._find_font_index(target_family)
        if idx < 0 and target_family:
            self._font_combo.addItem(target_family, target_family)
            idx = self._font_combo.count() - 1
        self._font_combo.setCurrentIndex(max(0, idx))
        self._font_combo.blockSignals(False)

        active_lyric_hex = self._config.lyric_text_color.upper()
        for hex_color, sw in self._lyric_color_buttons.items():
            sw.blockSignals(True)
            sw.setChecked(hex_color == active_lyric_hex)
            sw.blockSignals(False)

        self._font_slider.blockSignals(True)
        self._font_slider.setValue(self._config.lyric_font_size)
        self._font_slider.blockSignals(False)
        self._font_value_lbl.setText(f"{self._config.lyric_font_size}px")
        self._update_font_preview()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_fonts_populated()

    def _ensure_fonts_populated(self) -> None:
        """Lazy-enumerate system fonts only when the Appearance view is first opened."""
        if self._fonts_populated:
            return
        self._fonts_populated = True
        self._font_combo.blockSignals(True)
        self._populate_font_combo()
        target_family = self._config.lyric_font_family
        idx = self._find_font_index(target_family)
        if idx < 0 and target_family:
            self._font_combo.addItem(target_family, target_family)
            idx = self._font_combo.count() - 1
        self._font_combo.setCurrentIndex(max(0, idx))
        self._font_combo.blockSignals(False)

    def _populate_font_combo(self) -> None:
        self._font_combo.clear()
        self._font_combo.addItem("Default (Segoe UI)", "")

        installed = [
            fam for fam in QFontDatabase.families() if fam and not fam.startswith("@")
        ]
        installed_lookup = {fam.lower(): fam for fam in installed}
        added: set[str] = set()

        for fam in _CURATED_LYRIC_FONTS:
            actual = installed_lookup.get(fam.lower())
            if actual and actual.lower() not in added:
                self._font_combo.addItem(actual, actual)
                self._font_combo.setItemData(
                    self._font_combo.count() - 1,
                    QFont(actual, 10),
                    Qt.ItemDataRole.FontRole,
                )
                added.add(actual.lower())

        remaining = sorted(
            (fam for fam in installed if fam.lower() not in added),
            key=str.lower,
        )
        if remaining:
            self._font_combo.insertSeparator(self._font_combo.count())
            for fam in remaining:
                self._font_combo.addItem(fam, fam)
                self._font_combo.setItemData(
                    self._font_combo.count() - 1,
                    QFont(fam, 10),
                    Qt.ItemDataRole.FontRole,
                )

    def _find_font_index(self, family: str) -> int:
        needle = normalize_font_family(family).lower()
        for i in range(self._font_combo.count()):
            data = self._font_combo.itemData(i)
            if isinstance(data, str) and data.lower() == needle:
                return i
        return 0 if not needle else -1

    def _update_font_preview(self) -> None:
        preview_px = int(round(max(14, min(22, self._config.lyric_font_size)) * self._ui_scale))
        self._font_preview_lbl.set_preview_style(
            font_family=self._config.lyric_font_family,
            text_color=self._config.lyric_text_color,
            accent_color=self._config.accent_color,
            font_px=preview_px,
            karaoke_sweep=self._config.karaoke_sweep,
            karaoke_color=self._config.karaoke_color,
        )

    def _emit_updated(self) -> None:
        self.set_config(self._config)
        self.theme_changed.emit(self._config)

    def _select_preset(self, preset_key: str) -> None:
        preset = THEME_PRESETS.get(preset_key)
        if preset is None:
            return
        self._config.preset = preset.key
        self._config.accent_color = preset.accent_hex
        self._emit_updated()

    def _select_accent(self, hex_color: str) -> None:
        self._config.accent_color = hex_color.upper()
        self._emit_updated()

    def _pick_custom_color(self) -> None:
        initial = QColor(self._config.accent_color)
        chosen = QColorDialog.getColor(initial, self, "Choose Accent Color")
        if chosen.isValid():
            self._config.accent_color = chosen.name().upper()
            self._emit_updated()

    def _select_lyric_color(self, hex_color: str) -> None:
        self._config.lyric_text_color = hex_color.upper()
        self._emit_updated()

    def _pick_custom_lyric_color(self) -> None:
        initial = QColor(self._config.lyric_text_color)
        chosen = QColorDialog.getColor(initial, self, "Choose Lyrics Font Color")
        if chosen.isValid():
            self._config.lyric_text_color = chosen.name().upper()
            self._emit_updated()

    def _on_transparent_toggled(self, checked: bool) -> None:
        self._config.lyrics_only_transparent = bool(checked)
        self._emit_updated()

    def _on_dynamic_tint_toggled(self, checked: bool) -> None:
        self._config.dynamic_cover_tint = bool(checked)
        self._emit_updated()

    def _on_karaoke_sweep_toggled(self, checked: bool) -> None:
        self._config.karaoke_sweep = bool(checked)
        self._emit_updated()

    def _select_karaoke_color(self, hex_color: str) -> None:
        self._config.karaoke_color = hex_color.upper() if hex_color else ""
        self._emit_updated()

    def _pick_custom_karaoke_color(self) -> None:
        initial = QColor(self._config.karaoke_color or self._config.accent_color)
        chosen = QColorDialog.getColor(initial, self, "Choose Karaoke Highlight Color")
        if chosen.isValid():
            self._config.karaoke_color = chosen.name().upper()
            self._emit_updated()

    def _on_opacity_changed(self, value: int) -> None:
        self._config.background_opacity = int(value)
        self._opacity_value_lbl.setText(f"{value}%")
        self.theme_changed.emit(self._config.normalized())

    def _on_font_family_changed(self, index: int) -> None:
        data = self._font_combo.itemData(index)
        if data is None:
            return
        self._config.lyric_font_family = normalize_font_family(str(data))
        self._update_font_preview()
        self.theme_changed.emit(self._config.normalized())

    def _on_font_size_changed(self, value: int) -> None:
        self._config.lyric_font_size = int(value)
        self._font_value_lbl.setText(f"{value}px")
        self._update_font_preview()
        self.theme_changed.emit(self._config.normalized())

    def reset_defaults(self) -> None:
        self._config = ThemeConfig()
        self._emit_updated()

    # Backwards-compatible alias
    _reset_defaults = reset_defaults
