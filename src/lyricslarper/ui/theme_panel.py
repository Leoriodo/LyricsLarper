"""Live Theme Customization panel (presets, accent color, opacity, transparent mode, lyrics font)."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox,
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
    LYRIC_COLOR_SWATCHES,
    THEME_PRESETS,
    ThemeConfig,
    normalize_font_family,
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


class _IgnoreWheelFilter(QObject):
    """Prevents mouse-wheel scrolling from accidentally changing sliders/combos inside a scroll area."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel:
            event.ignore()
            return True
        return super().eventFilter(watched, event)


class ThemePanel(QWidget):
    """Interactive appearance customization panel with live preview."""

    theme_changed = Signal(object)  # ThemeConfig
    back_requested = Signal()
    switch_to_settings = Signal()

    def __init__(
        self,
        initial_config: ThemeConfig,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config = initial_config.normalized()
        self._no_wheel_filter = _IgnoreWheelFilter(self)
        self._preset_buttons: dict[str, QPushButton] = {}
        self._swatch_buttons: dict[str, QPushButton] = {}
        self._lyric_color_buttons: dict[str, QPushButton] = {}
        self._fonts_populated: bool = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 2, 0, 2)
        root.setSpacing(8)

        # Header with Theme / General switcher
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        heading = QLabel("Theme", self)
        heading.setObjectName("PanelHeading")
        header.addWidget(heading)

        gen_btn = QPushButton("General Settings", self)
        gen_btn.setObjectName("HistoryMiniBtn")
        gen_btn.clicked.connect(self.switch_to_settings.emit)
        header.addWidget(gen_btn)

        header.addStretch(1)

        reset_btn = QPushButton("Reset", self)
        reset_btn.setObjectName("ActionBtn")
        reset_btn.clicked.connect(self._reset_defaults)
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
        layout.setContentsMargins(2, 4, 6, 8)
        layout.setSpacing(12)

        # 1. Presets grid
        preset_lbl = QLabel("Theme Presets", body)
        preset_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(preset_lbl)

        preset_grid = QGridLayout()
        preset_grid.setSpacing(6)
        for idx, (key, preset) in enumerate(THEME_PRESETS.items()):
            btn = QPushButton(preset.name, body)
            btn.setObjectName("PresetCardBtn")
            btn.setCheckable(True)
            pr, pg, pb = preset.primary_rgb
            sr, sg, sb = preset.secondary_rgb
            btn.setStyleSheet(
                f"""
                QPushButton#PresetCardBtn {{
                    background: qlineargradient(
                        x1:0, y1:0, x2:1, y2:1,
                        stop:0 rgba({pr}, {pg}, {pb}, 0.85),
                        stop:1 rgba({sr}, {sg}, {sb}, 0.85)
                    );
                    border: 1px solid rgba(255, 255, 255, 0.16);
                    border-radius: 10px;
                    padding: 8px 10px;
                    color: #FFFFFF;
                    font-size: 12px;
                    font-weight: 600;
                    text-align: left;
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
            preset_grid.addWidget(btn, idx // 2, idx % 2)
        layout.addLayout(preset_grid)

        # 2. Accent color swatches + custom picker
        accent_lbl = QLabel("Accent Color", body)
        accent_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(accent_lbl)

        swatch_row = QHBoxLayout()
        swatch_row.setContentsMargins(0, 0, 0, 0)
        swatch_row.setSpacing(6)

        for hex_color in ACCENT_SWATCHES:
            sw = QPushButton("", body)
            sw.setFixedSize(24, 24)
            sw.setCheckable(True)
            sw.setToolTip(hex_color)
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.18);
                    border-radius: 12px;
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

        self._custom_color_btn = QPushButton("Custom...", body)
        self._custom_color_btn.setObjectName("ActionBtn")
        self._custom_color_btn.clicked.connect(self._pick_custom_color)
        swatch_row.addWidget(self._custom_color_btn)

        layout.addLayout(swatch_row)

        # 3. Lyrics-only transparent mode + dynamic cover art tint toggles
        self._transparent_cb = QCheckBox("Lyrics-only mode (no background, transparent)", body)
        self._transparent_cb.setObjectName("ThemeCheckBox")
        self._transparent_cb.toggled.connect(self._on_transparent_toggled)
        layout.addWidget(self._transparent_cb)

        transparent_hint = QLabel(
            "Hides the window background and chrome on the lyrics & overlay views so only floating lyrics appear. Hover over lyrics to reveal controls.",
            body,
        )
        transparent_hint.setObjectName("SettingHintLabel")
        transparent_hint.setWordWrap(True)
        layout.addWidget(transparent_hint)

        self._dynamic_tint_cb = QCheckBox("Dynamic ambient gradient from cover art", body)
        self._dynamic_tint_cb.setObjectName("ThemeCheckBox")
        self._dynamic_tint_cb.toggled.connect(self._on_dynamic_tint_toggled)
        layout.addWidget(self._dynamic_tint_cb)

        # 4. Window opacity slider
        op_header = QHBoxLayout()
        op_lbl = QLabel("Window Opacity", body)
        op_lbl.setObjectName("SettingSectionLabel")
        op_header.addWidget(op_lbl)
        op_header.addStretch(1)
        self._opacity_value_lbl = QLabel("90%", body)
        self._opacity_value_lbl.setObjectName("SettingValueLabel")
        op_header.addWidget(self._opacity_value_lbl)
        layout.addLayout(op_header)

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal, body)
        self._opacity_slider.setRange(55, 100)
        self._opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self._opacity_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._opacity_slider.installEventFilter(self._no_wheel_filter)
        layout.addWidget(self._opacity_slider)

        # 5. Lyrics font family selector + live preview
        ff_lbl = QLabel("Lyrics Font", body)
        ff_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(ff_lbl)

        self._font_combo = QComboBox(body)
        self._font_combo.setObjectName("SettingsCombo")
        self._font_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._font_combo.installEventFilter(self._no_wheel_filter)
        self._font_combo.addItem("Default (Segoe UI)", "")
        self._font_combo.currentIndexChanged.connect(self._on_font_family_changed)
        layout.addWidget(self._font_combo)

        self._font_preview_lbl = QLabel("♪ Singing along in real time ♪", body)
        self._font_preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._font_preview_lbl.setWordWrap(True)
        layout.addWidget(self._font_preview_lbl)

        # 5b. Lyrics font color swatches + custom picker
        fc_lbl = QLabel("Lyrics Font Color", body)
        fc_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(fc_lbl)

        lyric_color_row = QHBoxLayout()
        lyric_color_row.setContentsMargins(0, 0, 0, 0)
        lyric_color_row.setSpacing(6)

        for hex_color in LYRIC_COLOR_SWATCHES:
            sw = QPushButton("", body)
            sw.setFixedSize(24, 24)
            sw.setCheckable(True)
            sw.setToolTip(hex_color)
            checked_border = "#38BDF8" if hex_color.upper() == "#FFFFFF" else "#FFFFFF"
            sw.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {hex_color};
                    border: 2px solid rgba(255, 255, 255, 0.24);
                    border-radius: 12px;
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

        self._custom_lyric_color_btn = QPushButton("Custom...", body)
        self._custom_lyric_color_btn.setObjectName("ActionBtn")
        self._custom_lyric_color_btn.clicked.connect(self._pick_custom_lyric_color)
        lyric_color_row.addWidget(self._custom_lyric_color_btn)

        layout.addLayout(lyric_color_row)

        # 6. Lyric font size slider
        fs_header = QHBoxLayout()
        fs_lbl = QLabel("Lyrics Font Size", body)
        fs_lbl.setObjectName("SettingSectionLabel")
        fs_header.addWidget(fs_lbl)
        fs_header.addStretch(1)
        self._font_value_lbl = QLabel("19px", body)
        self._font_value_lbl.setObjectName("SettingValueLabel")
        fs_header.addWidget(self._font_value_lbl)
        layout.addLayout(fs_header)

        self._font_slider = QSlider(Qt.Orientation.Horizontal, body)
        self._font_slider.setRange(15, 26)
        self._font_slider.valueChanged.connect(self._on_font_size_changed)
        self._font_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._font_slider.installEventFilter(self._no_wheel_filter)
        layout.addWidget(self._font_slider)

        layout.addStretch(1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self.set_config(self._config)

    def set_config(self, config: ThemeConfig) -> None:
        self._config = config.normalized()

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

        self._dynamic_tint_cb.blockSignals(True)
        self._dynamic_tint_cb.setChecked(self._config.dynamic_cover_tint)
        self._dynamic_tint_cb.blockSignals(False)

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
        """Lazy-enumerate system fonts only when the Theme panel is first opened."""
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
        fam = self._config.lyric_font_family
        font_rule = f'font-family: "{fam}";' if fam else ""
        preview_px = max(14, min(22, self._config.lyric_font_size))
        color_hex = self._config.lyric_text_color
        self._font_preview_lbl.setStyleSheet(
            f"""
            QLabel {{
                color: {color_hex};
                {font_rule}
                font-size: {preview_px}px;
                font-weight: 700;
                background-color: rgba(255, 255, 255, 0.045);
                border-radius: 10px;
                padding: 8px 10px;
            }}
            """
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

    def _reset_defaults(self) -> None:
        self._config = ThemeConfig()
        self._emit_updated()
