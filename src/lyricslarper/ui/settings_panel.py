"""Unified 4-tab Settings & Appearance panel with frosted cards, pill switches, and hotkey capture."""

from __future__ import annotations

import os
import sys
import webbrowser
from typing import Optional

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import APP_VERSION, GITHUB_URL
from ..game_profiles import compute_overlay_preset_position, list_running_windowed_apps
from ..history import get_app_data_dir
from ..media_sync import is_smtc_available
from ..settings import AppSettings, GameOverlayProfile
from ..shortcuts import install_shortcuts, is_startup_enabled, set_startup_enabled
from ..theme import ThemeConfig
from ..translator import TRANSLATION_TARGETS
from ..updater import UpdateInfo, check_for_updates, download_and_apply_update
from ..vocal_fallback import download_whisper_model, is_model_downloaded, is_whisper_available
from .controls import (
    HotkeyCaptureButton,
    IgnoreWheelFilter,
    SegmentedTabs,
    SettingsCard,
    SettingToggleRow,
    ToggleSwitch,
)
from .theme_panel import ThemePanel


class _ModelDownloadWorker(QThread):
    """Downloads a local Whisper model in the background with byte progress signals."""

    progress_changed = Signal(float, float, float)  # (fraction 0..1, downloaded_mb, total_mb)
    completed = Signal(bool, str)  # (ok, message)

    def __init__(self, model_size: str, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._model_size = model_size

    def run(self) -> None:
        try:
            download_whisper_model(
                self._model_size,
                on_progress=self.progress_changed.emit,
            )
            self.completed.emit(True, f"AI model ({self._model_size}) ready")
        except Exception as exc:
            self.completed.emit(False, f"Download failed: {exc}")


class _UpdateCheckWorker(QThread):
    """Checks GitHub Releases for a newer LyricsLarper version off the UI thread."""

    result_ready = Signal(object)  # UpdateInfo

    def run(self) -> None:
        info = check_for_updates()
        self.result_ready.emit(info)


class _UpdateInstallWorker(QThread):
    """Downloads and applies a GitHub release ZIP off the UI thread."""

    progress_changed = Signal(float, str)  # (fraction 0..1, status_text)
    completed = Signal(bool, str)  # (ok, message)

    def __init__(self, info: UpdateInfo, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._info = info

    def run(self) -> None:
        ok, msg = download_and_apply_update(
            self._info,
            progress_cb=self.progress_changed.emit,
        )
        self.completed.emit(ok, msg)


def _make_scroll_tab(parent: QWidget) -> tuple[QScrollArea, QWidget, QVBoxLayout]:
    scroll = QScrollArea(parent)
    scroll.setObjectName("LyricsScrollArea")
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    body = QWidget(scroll)
    layout = QVBoxLayout(body)
    layout.setContentsMargins(0, 2, 4, 8)
    layout.setSpacing(10)
    scroll.setWidget(body)
    return scroll, body, layout


class SettingsPanel(QWidget):
    """Unified 4-tab Preferences view (Appearance, Audio, Overlay, Hotkeys & App)."""

    TAB_APPEARANCE = 0
    TAB_AUDIO = 1
    TAB_OVERLAY = 2
    TAB_HOTKEYS = 3

    settings_changed = Signal(object)  # AppSettings
    theme_changed = Signal(object)  # ThemeConfig
    hotkeys_apply_requested = Signal(dict)
    back_requested = Signal()
    switch_to_theme = Signal()
    status_message = Signal(str)
    relaunch_requested = Signal()
    quit_for_update_requested = Signal()
    update_available = Signal(str)  # latest version string, or "" when up to date

    _MODEL_CHOICES: list[tuple[str, str]] = [
        ("tiny", "Tiny — Fastest (~75 MB)"),
        ("base", "Base — Balanced (~145 MB)"),
        ("small", "Small — Best accuracy (~480 MB)"),
    ]

    _ROMANIZATION_CHOICES: list[tuple[str, str]] = [
        ("dual", "Original + Pronunciation (Romaji / Pinyin)"),
        ("replace", "Pronunciation Only (Replace non-Latin)"),
        ("off", "Off (Original script only)"),
    ]

    def __init__(
        self,
        initial_settings: AppSettings,
        initial_theme: Optional[ThemeConfig] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._settings = initial_settings.normalized()
        self._theme_config = (initial_theme or ThemeConfig()).normalized()
        self._no_wheel_filter = IgnoreWheelFilter(self)
        self._accent_hex: str = self._theme_config.accent_color
        self._dl_worker: Optional[_ModelDownloadWorker] = None
        self._upd_check_worker: Optional[_UpdateCheckWorker] = None
        self._upd_install_worker: Optional[_UpdateInstallWorker] = None
        self._pending_update: Optional[UpdateInfo] = None
        self._silent_update_check: bool = False
        self._games_populated: bool = False
        self._ui_scale: float = 1.0
        self._hk_tags: list[QLabel] = []
        self._hk_buttons: list[HotkeyCaptureButton] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 2, 0, 2)
        root.setSpacing(10)

        # Compact Header: Settings | [Reset Theme] [Done]
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        heading = QLabel("Settings", self)
        heading.setObjectName("PanelHeading")
        header.addWidget(heading)
        header.addStretch(1)

        self._reset_theme_btn = QPushButton("Reset Theme", self)
        self._reset_theme_btn.setObjectName("HistoryMiniBtn")
        self._reset_theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_theme_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header.addWidget(self._reset_theme_btn)

        done_btn = QPushButton("Done", self)
        done_btn.setObjectName("ActionBtn")
        done_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        done_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        done_btn.clicked.connect(self.back_requested.emit)
        header.addWidget(done_btn)
        root.addLayout(header)

        # Sleek 4-tab segmented bar
        self._tabs = SegmentedTabs(["Appearance", "Audio", "Overlay", "Hotkeys"], self)
        self._tabs.current_changed.connect(self._on_tab_changed)
        root.addWidget(self._tabs)

        self._tab_stack = QStackedWidget(self)
        root.addWidget(self._tab_stack, 1)

        # ---- Tab 0: Appearance (embedded ThemePanel) ----
        self.theme_panel = ThemePanel(self._theme_config, self._tab_stack, embedded=True)
        self.theme_panel.theme_changed.connect(self._on_embedded_theme_changed)
        self._reset_theme_btn.clicked.connect(self.theme_panel.reset_defaults)
        self._tab_stack.addWidget(self.theme_panel)

        # ---- Tab 1: Audio & Sync ----
        audio_scroll, audio_body, audio_layout = _make_scroll_tab(self._tab_stack)
        self._build_audio_tab(audio_body, audio_layout)
        self._tab_stack.addWidget(audio_scroll)

        # ---- Tab 2: Overlay & Games ----
        ov_scroll, ov_body, ov_layout = _make_scroll_tab(self._tab_stack)
        self._build_overlay_tab(ov_body, ov_layout)
        self._tab_stack.addWidget(ov_scroll)

        # ---- Tab 3: Hotkeys & App ----
        hk_scroll, hk_body, hk_layout = _make_scroll_tab(self._tab_stack)
        self._build_hotkeys_tab(hk_body, hk_layout)
        self._tab_stack.addWidget(hk_scroll)

        self._toggle_rows: list[SettingToggleRow] = [
            self._auto_spot_cb,
            self._smtc_cb,
            self._plain_scroll_cb,
            self._vocal_cb,
            self._ov_transparent_cb,
            self._auto_game_overlay_cb,
            self._startup_cb,
        ]
        self._toggle_switches: list[ToggleSwitch] = [self._gp_ghost_cb]

        self.set_settings(self._settings)
        self.set_theme_config(self._theme_config)
        self.select_tab(self.TAB_APPEARANCE)

    # ------------------------------------------------------------------
    # Tab Builders
    # ------------------------------------------------------------------

    def _build_audio_tab(self, body: QWidget, layout: QVBoxLayout) -> None:
        # Card 1: Playback & Sync
        sync_card = SettingsCard("Playback & Sync", parent=body)
        sc = sync_card.body_layout

        self._auto_spot_cb = SettingToggleRow(
            "Auto-Spot next song",
            "Re-identify automatically when the current track ends",
            parent=sync_card,
        )
        self._auto_spot_cb.toggled.connect(self._on_auto_spot_toggled)
        sc.addWidget(self._auto_spot_cb)

        smtc_ok = is_smtc_available()
        self._smtc_cb = SettingToggleRow(
            "Windows Media Sync (SMTC)",
            "Auto-sync pause, seeking, and skipped tracks with Spotify / browser",
            parent=sync_card,
        )
        self._smtc_cb.setEnabled(smtc_ok)
        if not smtc_ok:
            self._smtc_cb.setToolTip("Requires winrt-Windows.Media.Control on Windows")
        self._smtc_cb.toggled.connect(self._on_smtc_toggled)
        sc.addWidget(self._smtc_cb)

        self._plain_scroll_cb = SettingToggleRow(
            "Auto-scroll unsynced lyrics",
            "Estimate scroll pace from track duration when synced timestamps aren't available",
            parent=sync_card,
        )
        self._plain_scroll_cb.toggled.connect(self._on_plain_scroll_toggled)
        sc.addWidget(self._plain_scroll_cb)

        dur_header = QHBoxLayout()
        dur_lbl = QLabel("Audio Capture Window", sync_card)
        dur_lbl.setObjectName("SettingSectionLabel")
        dur_header.addWidget(dur_lbl)
        dur_header.addStretch(1)
        self._dur_val_lbl = QLabel("8.0s", sync_card)
        self._dur_val_lbl.setObjectName("SettingValueLabel")
        dur_header.addWidget(self._dur_val_lbl)
        sc.addLayout(dur_header)

        self._dur_slider = QSlider(Qt.Orientation.Horizontal, sync_card)
        self._dur_slider.setRange(40, 120)
        self._dur_slider.setSingleStep(5)
        self._dur_slider.setPageStep(10)
        self._dur_slider.valueChanged.connect(self._on_duration_changed)
        self._dur_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._dur_slider.installEventFilter(self._no_wheel_filter)
        sc.addWidget(self._dur_slider)

        rom_lbl = QLabel("Lyrics Pronunciation (Japanese, Korean, Chinese…)", sync_card)
        rom_lbl.setObjectName("SettingSectionLabel")
        sc.addWidget(rom_lbl)

        self._rom_combo = QComboBox(sync_card)
        self._rom_combo.setObjectName("SettingsCombo")
        for key, label in self._ROMANIZATION_CHOICES:
            self._rom_combo.addItem(label, key)
        self._rom_combo.currentIndexChanged.connect(self._on_romanization_changed)
        self._rom_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._rom_combo.installEventFilter(self._no_wheel_filter)
        sc.addWidget(self._rom_combo)

        trans_lbl = QLabel("Translate Foreign Lyrics", sync_card)
        trans_lbl.setObjectName("SettingSectionLabel")
        sc.addWidget(trans_lbl)

        self._trans_combo = QComboBox(sync_card)
        self._trans_combo.setObjectName("SettingsCombo")
        for code, label in TRANSLATION_TARGETS:
            self._trans_combo.addItem(label, code)
        self._trans_combo.currentIndexChanged.connect(self._on_translation_changed)
        self._trans_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._trans_combo.installEventFilter(self._no_wheel_filter)
        sc.addWidget(self._trans_combo)

        layout.addWidget(sync_card)

        # Card 2: Discord Local Vocal AI Fallback
        self._ai_badge = QLabel("", body)
        self._ai_badge.setObjectName("HistorySourceBadge")
        ai_card = SettingsCard("Discord Fallback — Local Vocal AI", badge=self._ai_badge, parent=body)
        ac = ai_card.body_layout

        whisper_ok = is_whisper_available()
        self._vocal_cb = SettingToggleRow(
            "Enable Vocal-to-Lyrics fallback",
            "Offline AI backup when Shazam misses on Discord music bots (zero API keys)",
            parent=ai_card,
        )
        self._vocal_cb.setEnabled(whisper_ok)
        if not whisper_ok:
            self._vocal_cb.setToolTip("Requires faster-whisper installed in .venv")
        self._vocal_cb.toggled.connect(self._on_vocal_toggled)
        ac.addWidget(self._vocal_cb)

        self._ai_details_widget = QWidget(ai_card)
        ai_det = QVBoxLayout(self._ai_details_widget)
        ai_det.setContentsMargins(0, 2, 0, 0)
        ai_det.setSpacing(6)

        model_row = QHBoxLayout()
        model_row.setSpacing(6)
        model_tag = QLabel("Model:", self._ai_details_widget)
        model_tag.setObjectName("SettingSectionLabel")
        model_row.addWidget(model_tag)

        self._model_combo = QComboBox(self._ai_details_widget)
        self._model_combo.setObjectName("SettingsCombo")
        self._model_combo.setEnabled(whisper_ok)
        for key, label in self._MODEL_CHOICES:
            self._model_combo.addItem(label, key)
        self._model_combo.currentIndexChanged.connect(self._on_model_changed)
        self._model_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._model_combo.installEventFilter(self._no_wheel_filter)
        model_row.addWidget(self._model_combo, 1)

        self._dl_model_btn = QPushButton("Download", self._ai_details_widget)
        self._dl_model_btn.setObjectName("HistoryMiniBtn")
        self._dl_model_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dl_model_btn.setToolTip("Download this local AI model now")
        self._dl_model_btn.setVisible(False)
        self._dl_model_btn.clicked.connect(self._on_download_model)
        model_row.addWidget(self._dl_model_btn)
        ai_det.addLayout(model_row)

        self._dl_box = QWidget(self._ai_details_widget)
        dl_layout = QVBoxLayout(self._dl_box)
        dl_layout.setContentsMargins(0, 0, 0, 0)
        dl_layout.setSpacing(4)

        self._dl_status_lbl = QLabel("Downloading AI model...", self._dl_box)
        self._dl_status_lbl.setObjectName("DownloadStatusLabel")
        dl_layout.addWidget(self._dl_status_lbl)

        self._dl_bar = QProgressBar(self._dl_box)
        self._dl_bar.setObjectName("ModelDownloadBar")
        self._dl_bar.setRange(0, 100)
        self._dl_bar.setValue(0)
        self._dl_bar.setTextVisible(False)
        dl_layout.addWidget(self._dl_bar)

        self._dl_box.setVisible(False)
        ai_det.addWidget(self._dl_box)

        ac.addWidget(self._ai_details_widget)
        layout.addWidget(ai_card)
        layout.addStretch(1)

    def _build_overlay_tab(self, body: QWidget, layout: QVBoxLayout) -> None:
        # Card 1: Overlay Behavior
        ov_card = SettingsCard("Overlay Behavior", parent=body)
        oc = ov_card.body_layout

        self._ov_transparent_cb = SettingToggleRow(
            "Lyrics-Only Transparent Mode",
            "Hide the overlay card so only floating lyrics appear over games",
            checked=self._theme_config.lyrics_only_transparent,
            parent=ov_card,
        )
        self._ov_transparent_cb.toggled.connect(self._on_overlay_transparent_toggled)
        oc.addWidget(self._ov_transparent_cb)

        self._auto_game_overlay_cb = SettingToggleRow(
            "Auto-activate for profiled games",
            "Snap to each game's saved overlay position when that game is focused",
            parent=ov_card,
        )
        self._auto_game_overlay_cb.toggled.connect(self._on_auto_game_overlay_toggled)
        oc.addWidget(self._auto_game_overlay_cb)

        layout.addWidget(ov_card)

        # Card 2: Saved App & Game Positions
        gp_card = SettingsCard("Saved App & Game Positions", parent=body)
        gc = gp_card.body_layout

        gp_hint = QLabel(
            "Drag the Compact Overlay while any app or game is focused and LyricsLarper automatically "
            "remembers its exact position for that app. Turn on Auto for any game to launch the overlay "
            "automatically when you play it (toggle Click-Through anytime with Ctrl+Alt+T or the tray icon).",
            gp_card,
        )
        gp_hint.setObjectName("SettingHintLabel")
        gp_hint.setWordWrap(True)
        gc.addWidget(gp_hint)

        gp_add_row1 = QHBoxLayout()
        gp_add_row1.setSpacing(6)
        self._gp_proc_combo = QComboBox(gp_card)
        self._gp_proc_combo.setObjectName("SettingsCombo")
        self._gp_proc_combo.setEditable(True)
        self._gp_proc_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        if self._gp_proc_combo.lineEdit() is not None:
            self._gp_proc_combo.lineEdit().setPlaceholderText("Game .exe (e.g. VALORANT.exe, cs2.exe)")
        self._gp_proc_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._gp_proc_combo.installEventFilter(self._no_wheel_filter)
        gp_add_row1.addWidget(self._gp_proc_combo, 1)

        gp_refresh_btn = QPushButton("↻", gp_card)
        gp_refresh_btn.setObjectName("HistoryMiniBtn")
        gp_refresh_btn.setFixedSize(32, 30)
        gp_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        gp_refresh_btn.setToolTip("Refresh running games & apps")
        gp_refresh_btn.clicked.connect(self._refresh_running_games_combo)
        gp_add_row1.addWidget(gp_refresh_btn)
        gc.addLayout(gp_add_row1)

        gp_add_row2 = QHBoxLayout()
        gp_add_row2.setSpacing(8)
        self._gp_pos_combo = QComboBox(gp_card)
        self._gp_pos_combo.setObjectName("SettingsCombo")
        for key, label in (
            ("current", "Current Overlay Pos"),
            ("top-center", "Top-Center"),
            ("top-left", "Top-Left"),
            ("top-right", "Top-Right"),
            ("bottom-center", "Bottom-Center"),
            ("bottom-left", "Bottom-Left"),
            ("bottom-right", "Bottom-Right"),
        ):
            self._gp_pos_combo.addItem(label, key)
        self._gp_pos_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._gp_pos_combo.installEventFilter(self._no_wheel_filter)
        gp_add_row2.addWidget(self._gp_pos_combo, 1)

        ghost_lbl = QLabel("Click-Through", gp_card)
        ghost_lbl.setObjectName("SettingSectionLabel")
        ghost_lbl.setToolTip("Mouse clicks pass through the lyrics straight into your game")
        gp_add_row2.addWidget(ghost_lbl)

        self._gp_ghost_cb = ToggleSwitch(checked=True, accent_hex=self._accent_hex, parent=gp_card)
        self._gp_ghost_cb.setToolTip("Auto-enable Click-Through (clicks pass into game) when focused")
        gp_add_row2.addWidget(self._gp_ghost_cb)

        gp_add_btn = QPushButton("+ Add", gp_card)
        gp_add_btn.setObjectName("ActionBtn")
        gp_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        gp_add_btn.clicked.connect(self._on_add_game_profile)
        gp_add_row2.addWidget(gp_add_btn)
        gc.addLayout(gp_add_row2)

        self._gp_list_container = QWidget(gp_card)
        self._gp_list_layout = QVBoxLayout(self._gp_list_container)
        self._gp_list_layout.setContentsMargins(0, 2, 0, 0)
        self._gp_list_layout.setSpacing(6)
        gc.addWidget(self._gp_list_container)

        layout.addWidget(gp_card)
        layout.addStretch(1)

    def _build_hotkeys_tab(self, body: QWidget, layout: QVBoxLayout) -> None:
        # Card 1: Global Hotkeys (click-to-record + collapsible optional shortcuts)
        hk_card = SettingsCard("Global Hotkeys", parent=body)
        hc = hk_card.body_layout

        hk_hint = QLabel("Click any shortcut to record a new key combo. Changes apply right away.", hk_card)
        hk_hint.setObjectName("SettingHintLabel")
        hk_hint.setWordWrap(True)
        hc.addWidget(hk_hint)

        def _make_hk_row(
            container_layout: QVBoxLayout,
            parent_w: QWidget,
            label: str,
            allow_clear: bool = True,
            placeholder: str = "Not set",
        ) -> HotkeyCaptureButton:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            tag = QLabel(label, parent_w)
            tag.setObjectName("SettingRowTitle")
            tag.setFixedWidth(116)
            self._hk_tags.append(tag)
            row.addWidget(tag)
            btn = HotkeyCaptureButton(allow_clear=allow_clear, placeholder=placeholder, parent=parent_w)
            btn.hotkey_changed.connect(self._on_apply_hotkeys)
            self._hk_buttons.append(btn)
            row.addWidget(btn, 1)
            container_layout.addLayout(row)
            return btn

        self._identify_hk_edit = _make_hk_row(hc, hk_card, "Identify Song", allow_clear=False)
        self._clickthrough_hk_edit = _make_hk_row(hc, hk_card, "Click-Through", allow_clear=True)

        self._more_hk_btn = QPushButton("▸  More shortcuts (Overlay, Pause, Nudge)", hk_card)
        self._more_hk_btn.setObjectName("CollapseToggleBtn")
        self._more_hk_btn.setCheckable(True)
        self._more_hk_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._more_hk_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._more_hk_btn.toggled.connect(self._on_more_hotkeys_toggled)
        hc.addWidget(self._more_hk_btn)

        self._opt_hk_box = QWidget(hk_card)
        opt_layout = QVBoxLayout(self._opt_hk_box)
        opt_layout.setContentsMargins(0, 2, 0, 0)
        opt_layout.setSpacing(8)

        self._overlay_hk_edit = _make_hk_row(opt_layout, self._opt_hk_box, "Overlay Mode")
        self._pause_hk_edit = _make_hk_row(opt_layout, self._opt_hk_box, "Play / Pause")
        self._nudge_back_hk_edit = _make_hk_row(opt_layout, self._opt_hk_box, "Nudge -0.5s")
        self._nudge_fwd_hk_edit = _make_hk_row(opt_layout, self._opt_hk_box, "Nudge +0.5s")

        self._opt_hk_box.setVisible(False)
        hc.addWidget(self._opt_hk_box)
        layout.addWidget(hk_card)

        # Card 2: Windows & Updates
        self._ver_badge = QLabel(f"v{APP_VERSION}", body)
        self._ver_badge.setObjectName("HistorySourceBadge")
        sys_card = SettingsCard("Windows & Updates", badge=self._ver_badge, parent=body)
        yc = sys_card.body_layout

        self._startup_cb = SettingToggleRow(
            "Launch at Windows startup",
            "Start silently in the System Tray when you sign in",
            checked=is_startup_enabled(),
            parent=sys_card,
        )
        self._startup_cb.toggled.connect(self._on_startup_toggled)
        yc.addWidget(self._startup_cb)

        win_row = QHBoxLayout()
        win_row.setSpacing(6)
        shortcuts_btn = QPushButton("Install Shortcuts", sys_card)
        shortcuts_btn.setObjectName("ActionBtn")
        shortcuts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        shortcuts_btn.setToolTip("Create Start Menu & Desktop shortcuts")
        shortcuts_btn.clicked.connect(self._on_install_shortcuts)
        win_row.addWidget(shortcuts_btn, 1)

        open_data_btn = QPushButton("Data && Logs", sys_card)
        open_data_btn.setObjectName("ActionBtn")
        open_data_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_data_btn.clicked.connect(self._on_open_data_dir)
        win_row.addWidget(open_data_btn, 1)
        yc.addLayout(win_row)

        upd_btn_row = QHBoxLayout()
        upd_btn_row.setSpacing(6)

        self._check_upd_btn = QPushButton("Check Updates", sys_card)
        self._check_upd_btn.setObjectName("ActionBtn")
        self._check_upd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._check_upd_btn.clicked.connect(self.trigger_update_check)
        upd_btn_row.addWidget(self._check_upd_btn, 1)

        self._install_upd_btn = QPushButton("Install Update", sys_card)
        self._install_upd_btn.setObjectName("IdentifyBtn")
        self._install_upd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._install_upd_btn.setVisible(False)
        self._install_upd_btn.clicked.connect(self._on_install_update)
        upd_btn_row.addWidget(self._install_upd_btn, 1)

        self._github_btn = QPushButton("GitHub", sys_card)
        self._github_btn.setObjectName("ActionBtn")
        self._github_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._github_btn.setToolTip(GITHUB_URL)
        self._github_btn.clicked.connect(self._on_open_github)
        upd_btn_row.addWidget(self._github_btn)
        yc.addLayout(upd_btn_row)

        self._upd_status_lbl = QLabel("", sys_card)
        self._upd_status_lbl.setObjectName("SettingHintLabel")
        self._upd_status_lbl.setWordWrap(True)
        self._upd_status_lbl.setVisible(False)
        yc.addWidget(self._upd_status_lbl)

        self._upd_bar = QProgressBar(sys_card)
        self._upd_bar.setObjectName("ModelDownloadBar")
        self._upd_bar.setRange(0, 100)
        self._upd_bar.setValue(0)
        self._upd_bar.setTextVisible(False)
        self._upd_bar.setVisible(False)
        yc.addWidget(self._upd_bar)

        layout.addWidget(sys_card)
        layout.addStretch(1)

    # ------------------------------------------------------------------
    # Tab Selection & Theme Sync
    # ------------------------------------------------------------------

    def select_tab(self, index: int) -> None:
        clamped = max(0, min(self._tab_stack.count() - 1, int(index)))
        self._tabs.set_current_index(clamped)
        self._on_tab_changed(clamped)

    def _on_tab_changed(self, index: int) -> None:
        self._tab_stack.setCurrentIndex(index)
        self._reset_theme_btn.setVisible(index == self.TAB_APPEARANCE)
        if index == self.TAB_OVERLAY and not self._games_populated:
            self._games_populated = True
            self._refresh_running_games_combo()

    def set_theme_config(self, config: ThemeConfig) -> None:
        cfg = config.normalized()
        self._theme_config = cfg
        self.set_accent_color(cfg.accent_color)
        self.theme_panel.set_config(cfg)
        self._ov_transparent_cb.blockSignals(True)
        self._ov_transparent_cb.setChecked(cfg.lyrics_only_transparent)
        self._ov_transparent_cb.blockSignals(False)

    def set_accent_color(self, hex_color: str) -> None:
        self._accent_hex = hex_color
        self.theme_panel.set_accent_color(hex_color)
        for row in self._toggle_rows:
            row.set_accent_color(hex_color)
        for sw in self._toggle_switches:
            sw.set_accent_color(hex_color)
        for sw in self._gp_list_container.findChildren(ToggleSwitch):
            sw.set_accent_color(hex_color)

    def set_ui_scale(self, scale: float) -> None:
        s = max(1.0, min(1.6, float(scale)))
        if abs(s - self._ui_scale) < 0.005:
            return
        self._ui_scale = s
        self.theme_panel.set_ui_scale(s)
        for row in self._toggle_rows:
            row.set_ui_scale(s)
        for sw in self._toggle_switches:
            sw.set_ui_scale(s)
        for sw in self._gp_list_container.findChildren(ToggleSwitch):
            sw.set_ui_scale(s)
        tag_w = int(round(116 * s))
        for tag in self._hk_tags:
            tag.setFixedWidth(tag_w)
        for btn in self._hk_buttons:
            btn.set_ui_scale(s)

    def _on_embedded_theme_changed(self, config: ThemeConfig) -> None:
        cfg = config.normalized()
        self._theme_config = cfg
        self._ov_transparent_cb.blockSignals(True)
        self._ov_transparent_cb.setChecked(cfg.lyrics_only_transparent)
        self._ov_transparent_cb.blockSignals(False)
        self.theme_changed.emit(cfg)

    def _on_overlay_transparent_toggled(self, checked: bool) -> None:
        cfg = ThemeConfig.from_dict(self._theme_config.to_dict())
        cfg.lyrics_only_transparent = bool(checked)
        self._theme_config = cfg
        self.theme_panel.set_config(cfg)
        self.theme_changed.emit(cfg)

    def _on_more_hotkeys_toggled(self, checked: bool) -> None:
        self._opt_hk_box.setVisible(bool(checked))
        arrow = "▾" if checked else "▸"
        self._more_hk_btn.setText(f"{arrow}  More shortcuts (Overlay, Pause, Nudge)")

    # ------------------------------------------------------------------
    # Settings Load / Save
    # ------------------------------------------------------------------

    def sync_runtime_settings(
        self,
        settings: AppSettings,
        rebuild_profiles: bool = True,
    ) -> None:
        """Keep SettingsPanel synced with live geometry & auto-saved overlay positions."""
        norm = settings.normalized()
        profiles_changed = norm.game_profiles != self._settings.game_profiles
        self._settings.normal_geometry = norm.normal_geometry
        self._settings.overlay_position = norm.overlay_position
        self._settings.game_profiles = norm.game_profiles
        if rebuild_profiles and profiles_changed:
            self._rebuild_game_profiles_list()

    def set_settings(self, settings: AppSettings) -> None:
        self._settings = settings.normalized()

        self._vocal_cb.blockSignals(True)
        self._vocal_cb.setChecked(self._settings.vocal_fallback_enabled)
        self._vocal_cb.blockSignals(False)
        self._ai_details_widget.setVisible(
            self._settings.vocal_fallback_enabled and is_whisper_available()
        )

        self._model_combo.blockSignals(True)
        idx = self._model_combo.findData(self._settings.vocal_model_size)
        self._model_combo.setCurrentIndex(idx if idx >= 0 else 2)
        self._model_combo.blockSignals(False)
        self._update_ai_badge()

        self._identify_hk_edit.setText(self._settings.identify_hotkey)
        self._clickthrough_hk_edit.setText(self._settings.clickthrough_hotkey)
        self._overlay_hk_edit.setText(self._settings.overlay_hotkey)
        self._pause_hk_edit.setText(self._settings.pause_hotkey)
        self._nudge_back_hk_edit.setText(self._settings.nudge_back_hotkey)
        self._nudge_fwd_hk_edit.setText(self._settings.nudge_fwd_hotkey)

        has_optional = any(
            (
                self._settings.overlay_hotkey,
                self._settings.pause_hotkey,
                self._settings.nudge_back_hotkey,
                self._settings.nudge_fwd_hotkey,
            )
        )
        if has_optional and not self._more_hk_btn.isChecked():
            self._more_hk_btn.setChecked(True)

        tenths = int(round(self._settings.capture_duration * 10))
        self._dur_slider.blockSignals(True)
        self._dur_slider.setValue(max(40, min(120, tenths)))
        self._dur_slider.blockSignals(False)
        self._dur_val_lbl.setText(f"{self._settings.capture_duration:.1f}s")

        self._auto_spot_cb.blockSignals(True)
        self._auto_spot_cb.setChecked(self._settings.auto_spot)
        self._auto_spot_cb.blockSignals(False)

        self._smtc_cb.blockSignals(True)
        self._smtc_cb.setChecked(self._settings.auto_media_sync)
        self._smtc_cb.blockSignals(False)

        self._plain_scroll_cb.blockSignals(True)
        self._plain_scroll_cb.setChecked(self._settings.plain_auto_scroll)
        self._plain_scroll_cb.blockSignals(False)

        self._rom_combo.blockSignals(True)
        rom_idx = self._rom_combo.findData(self._settings.romanization_mode)
        self._rom_combo.setCurrentIndex(rom_idx if rom_idx >= 0 else 0)
        self._rom_combo.blockSignals(False)

        self._trans_combo.blockSignals(True)
        tr_idx = self._trans_combo.findData(self._settings.translation_target)
        self._trans_combo.setCurrentIndex(tr_idx if tr_idx >= 0 else 0)
        self._trans_combo.blockSignals(False)

        self._auto_game_overlay_cb.blockSignals(True)
        self._auto_game_overlay_cb.setChecked(self._settings.auto_game_overlay)
        self._auto_game_overlay_cb.blockSignals(False)
        self._rebuild_game_profiles_list()

    def _update_ai_badge(self) -> None:
        if not is_whisper_available():
            self._ai_badge.setText("Not installed")
            self._dl_model_btn.setVisible(False)
            return
        if not self._settings.vocal_fallback_enabled:
            self._ai_badge.setText("Off")
            self._dl_model_btn.setVisible(False)
            return
        downloading = self._dl_worker is not None and self._dl_worker.isRunning()
        if downloading:
            self._ai_badge.setText("Downloading…")
            self._dl_model_btn.setVisible(False)
            return
        if is_model_downloaded(self._settings.vocal_model_size):
            self._ai_badge.setText(f"Ready ({self._settings.vocal_model_size})")
            self._dl_model_btn.setVisible(False)
        else:
            self._ai_badge.setText("Not downloaded")
            self._dl_model_btn.setVisible(True)

    def _on_vocal_toggled(self, checked: bool) -> None:
        self._settings.vocal_fallback_enabled = bool(checked)
        self._ai_details_widget.setVisible(bool(checked) and is_whisper_available())
        self._update_ai_badge()
        self.settings_changed.emit(self._settings.normalized())

    def _on_model_changed(self, _index: int) -> None:
        size = str(self._model_combo.currentData() or "small")
        self._settings.vocal_model_size = size
        self._update_ai_badge()
        self.settings_changed.emit(self._settings.normalized())

    def _on_download_model(self) -> None:
        if self._dl_worker is not None and self._dl_worker.isRunning():
            return
        size = self._settings.vocal_model_size
        self._dl_model_btn.setVisible(False)
        self._model_combo.setEnabled(False)
        self._dl_bar.setRange(0, 100)
        self._dl_bar.setValue(0)
        self._dl_status_lbl.setText(f"Downloading Vocal AI ({size})... 0%")
        self._dl_box.setVisible(True)
        self._ai_badge.setText("Downloading…")

        worker = _ModelDownloadWorker(size, parent=self)
        worker.progress_changed.connect(self._on_download_progress)
        worker.completed.connect(self._on_download_completed)
        worker.finished.connect(self._on_download_worker_done)
        self._dl_worker = worker
        worker.start()

    def _on_download_progress(self, frac: float, dl_mb: float, tot_mb: float) -> None:
        pct = int(round(max(0.0, min(1.0, frac)) * 100))
        self._dl_bar.setValue(pct)
        size = self._settings.vocal_model_size
        if tot_mb > 0 and dl_mb > 0:
            self._dl_status_lbl.setText(
                f"Downloading Vocal AI ({size})... {pct}% ({dl_mb:.0f} / {tot_mb:.0f} MB)"
            )
        else:
            self._dl_status_lbl.setText(f"Downloading Vocal AI ({size})... {pct}%")

    def _on_download_completed(self, ok: bool, message: str) -> None:
        self._dl_box.setVisible(False)
        self.status_message.emit(message)
        if not ok:
            self._ai_badge.setText("Download failed")

    def _on_download_worker_done(self) -> None:
        self._dl_worker = None
        self._model_combo.setEnabled(is_whisper_available())
        self._update_ai_badge()

    def _on_apply_hotkeys(self, _changed_value: str = "") -> None:
        id_hk = self._identify_hk_edit.text().strip()
        ct_hk = self._clickthrough_hk_edit.text().strip()
        ov_hk = self._overlay_hk_edit.text().strip()
        pause_hk = self._pause_hk_edit.text().strip()
        nb_hk = self._nudge_back_hk_edit.text().strip()
        nf_hk = self._nudge_fwd_hk_edit.text().strip()
        if not id_hk:
            self.status_message.emit("Identify hotkey cannot be empty")
            return
        self._settings.identify_hotkey = id_hk
        self._settings.clickthrough_hotkey = ct_hk
        self._settings.overlay_hotkey = ov_hk
        self._settings.pause_hotkey = pause_hk
        self._settings.nudge_back_hotkey = nb_hk
        self._settings.nudge_fwd_hotkey = nf_hk
        self.hotkeys_apply_requested.emit(
            {
                "identify": id_hk,
                "clickthrough": ct_hk,
                "overlay": ov_hk,
                "pause": pause_hk,
                "nudge_back": nb_hk,
                "nudge_fwd": nf_hk,
            }
        )
        self.settings_changed.emit(self._settings.normalized())

    def _on_duration_changed(self, value: int) -> None:
        snapped = round(value / 5) * 5
        sec = snapped / 10.0
        self._settings.capture_duration = sec
        self._dur_val_lbl.setText(f"{sec:.1f}s")
        self.settings_changed.emit(self._settings.normalized())

    def _on_auto_spot_toggled(self, checked: bool) -> None:
        self._settings.auto_spot = bool(checked)
        self.settings_changed.emit(self._settings.normalized())

    def _on_smtc_toggled(self, checked: bool) -> None:
        self._settings.auto_media_sync = bool(checked)
        self.settings_changed.emit(self._settings.normalized())

    def _on_plain_scroll_toggled(self, checked: bool) -> None:
        self._settings.plain_auto_scroll = bool(checked)
        self.settings_changed.emit(self._settings.normalized())

    def _on_romanization_changed(self, _index: int) -> None:
        mode = str(self._rom_combo.currentData() or "dual")
        self._settings.romanization_mode = mode
        self.settings_changed.emit(self._settings.normalized())

    def _on_translation_changed(self, _index: int) -> None:
        target = str(self._trans_combo.currentData() or "off")
        self._settings.translation_target = target
        self.settings_changed.emit(self._settings.normalized())

    def _on_auto_game_overlay_toggled(self, checked: bool) -> None:
        self._settings.auto_game_overlay = bool(checked)
        self.settings_changed.emit(self._settings.normalized())

    def _refresh_running_games_combo(self) -> None:
        current_text = self._gp_proc_combo.currentText().strip()
        self._gp_proc_combo.clear()
        for proc_name, title in list_running_windowed_apps():
            short_title = title[:28] + "…" if len(title) > 29 else title
            self._gp_proc_combo.addItem(f"{proc_name}  ({short_title})", (proc_name, title))
        self._gp_proc_combo.setCurrentText(current_text)

    def _primary_screen_rect(self) -> tuple[int, int, int, int]:
        screen = QApplication.primaryScreen()
        if screen is not None:
            g = screen.availableGeometry()
            return (g.x(), g.y(), g.width(), g.height())
        return (0, 0, 1920, 1080)

    def _resolve_profile_pos(self, preset_key: str) -> tuple[int, int]:
        if preset_key == "current" and self._settings.overlay_position:
            return (int(self._settings.overlay_position[0]), int(self._settings.overlay_position[1]))
        return compute_overlay_preset_position(
            "top-center" if preset_key == "current" else preset_key,
            self._primary_screen_rect(),
        )

    def _on_add_game_profile(self) -> None:
        idx = self._gp_proc_combo.currentIndex()
        raw_text = self._gp_proc_combo.currentText().strip()
        proc_name = ""
        disp_name = ""
        if idx >= 0 and raw_text == self._gp_proc_combo.itemText(idx):
            data = self._gp_proc_combo.itemData(idx)
            if isinstance(data, tuple) and len(data) == 2:
                proc_name, disp_name = str(data[0]).strip(), str(data[1]).strip()
        if not proc_name:
            proc_name = raw_text.split("  (", 1)[0].strip()
        if not proc_name:
            self.status_message.emit("Pick a running app or type a game .exe first")
            return
        if not proc_name.lower().endswith(".exe"):
            proc_name += ".exe"
        if len(disp_name) > 26:
            disp_name = ""

        preset_key = str(self._gp_pos_combo.currentData() or "current")
        ox, oy = self._resolve_profile_pos(preset_key)
        ghost = self._gp_ghost_cb.isChecked()

        profiles = [
            p for p in self._settings.get_game_profiles()
            if p.process_name.lower() != proc_name.lower()
        ]
        profiles.append(
            GameOverlayProfile(
                process_name=proc_name,
                display_name=disp_name,
                overlay_x=ox,
                overlay_y=oy,
                click_through=ghost,
                enabled=True,
            )
        )
        self._settings.set_game_profiles(profiles)
        if not self._settings.auto_game_overlay:
            self._settings.auto_game_overlay = True
            self._auto_game_overlay_cb.blockSignals(True)
            self._auto_game_overlay_cb.setChecked(True)
            self._auto_game_overlay_cb.blockSignals(False)
        self._gp_proc_combo.setCurrentText("")
        self._rebuild_game_profiles_list()
        self.settings_changed.emit(self._settings.normalized())
        self.status_message.emit(f"Saved game profile: {proc_name} ({ox}, {oy})")

    def _rebuild_game_profiles_list(self) -> None:
        while self._gp_list_layout.count():
            item = self._gp_list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        profiles = self._settings.get_game_profiles()
        if not profiles:
            empty = QLabel(
                "No saved app positions yet. Drag the Compact Overlay while an app or game is focused, or add one above.",
                self._gp_list_container,
            )
            empty.setObjectName("SettingHintLabel")
            empty.setWordWrap(True)
            self._gp_list_layout.addWidget(empty)
            return

        for prof in profiles:
            card = QFrame(self._gp_list_container)
            card.setObjectName("HistoryCard")
            col = QVBoxLayout(card)
            col.setContentsMargins(10, 7, 8, 7)
            col.setSpacing(6)

            top_row = QHBoxLayout()
            top_row.setContentsMargins(0, 0, 0, 0)
            top_row.setSpacing(6)

            meta = QLabel(
                f"<b>{prof.label}</b><br>"
                f"<span style='color:rgba(148,163,184,0.85);font-size:10px;'>"
                f"{prof.process_name} • ({prof.overlay_x}, {prof.overlay_y})</span>",
                card,
            )
            meta.setTextFormat(Qt.TextFormat.RichText)
            top_row.addWidget(meta, 1)

            del_btn = QPushButton("×", card)
            del_btn.setObjectName("HistoryDeleteBtn")
            del_btn.setFixedWidth(24)
            del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            del_btn.setToolTip("Remove saved position")
            del_btn.clicked.connect(
                lambda _=False, pname=prof.process_name: self._on_delete_game_profile(pname)
            )
            top_row.addWidget(del_btn)
            col.addLayout(top_row)

            ctrl_row = QHBoxLayout()
            ctrl_row.setContentsMargins(0, 0, 0, 0)
            ctrl_row.setSpacing(6)

            auto_tag = QLabel("Auto-Overlay", card)
            auto_tag.setObjectName("SettingHintLabel")
            auto_tag.setToolTip("Automatically open Compact Overlay whenever this app/game is focused")
            ctrl_row.addWidget(auto_tag)

            auto_sw = ToggleSwitch(checked=prof.auto_activate, accent_hex=self._accent_hex, parent=card)
            auto_sw.set_ui_scale(self._ui_scale)
            auto_sw.setToolTip("Auto-open Compact Overlay when focused (off = remember position only)")
            auto_sw.toggled.connect(
                lambda checked, pname=prof.process_name: self._on_toggle_profile_auto(pname, checked)
            )
            ctrl_row.addWidget(auto_sw)

            ctrl_row.addStretch(1)

            ct_tag = QLabel("Click-Through", card)
            ct_tag.setObjectName("SettingHintLabel")
            ct_tag.setToolTip("Mouse clicks pass through the lyrics straight into your game")
            ctrl_row.addWidget(ct_tag)

            ghost_sw = ToggleSwitch(checked=prof.click_through, accent_hex=self._accent_hex, parent=card)
            ghost_sw.set_ui_scale(self._ui_scale)
            ghost_sw.setToolTip("Auto-enable Click-Through when this game is focused")
            ghost_sw.toggled.connect(
                lambda checked, pname=prof.process_name: self._on_toggle_profile_ghost(pname, checked)
            )
            ctrl_row.addWidget(ghost_sw)
            col.addLayout(ctrl_row)

            self._gp_list_layout.addWidget(card)

    def _on_toggle_profile_auto(self, proc_name: str, auto_activate: bool) -> None:
        profiles = self._settings.get_game_profiles()
        for p in profiles:
            if p.process_name.lower() == proc_name.lower():
                p.auto_activate = bool(auto_activate)
                break
        self._settings.set_game_profiles(profiles)
        if auto_activate and not self._settings.auto_game_overlay:
            self._settings.auto_game_overlay = True
            self._auto_game_overlay_cb.blockSignals(True)
            self._auto_game_overlay_cb.setChecked(True)
            self._auto_game_overlay_cb.blockSignals(False)
        self.settings_changed.emit(self._settings.normalized())

    def _on_toggle_profile_ghost(self, proc_name: str, ghost: bool) -> None:
        profiles = self._settings.get_game_profiles()
        for p in profiles:
            if p.process_name.lower() == proc_name.lower():
                p.click_through = bool(ghost)
                break
        self._settings.set_game_profiles(profiles)
        self.settings_changed.emit(self._settings.normalized())

    def _on_snap_profile_pos(self, proc_name: str) -> None:
        if not self._settings.overlay_position:
            self.status_message.emit("Move the Overlay once first to capture its position")
            return
        ox, oy = int(self._settings.overlay_position[0]), int(self._settings.overlay_position[1])
        profiles = self._settings.get_game_profiles()
        for p in profiles:
            if p.process_name.lower() == proc_name.lower():
                p.overlay_x = ox
                p.overlay_y = oy
                break
        self._settings.set_game_profiles(profiles)
        self._rebuild_game_profiles_list()
        self.settings_changed.emit(self._settings.normalized())
        self.status_message.emit(f"Updated {proc_name} overlay position to ({ox}, {oy})")

    def _on_delete_game_profile(self, proc_name: str) -> None:
        profiles = [
            p for p in self._settings.get_game_profiles()
            if p.process_name.lower() != proc_name.lower()
        ]
        self._settings.set_game_profiles(profiles)
        self._rebuild_game_profiles_list()
        self.settings_changed.emit(self._settings.normalized())
        self.status_message.emit(f"Removed profile: {proc_name}")

    def _on_startup_toggled(self, checked: bool) -> None:
        ok = set_startup_enabled(bool(checked))
        if ok:
            self.status_message.emit(
                "Windows startup enabled" if checked else "Windows startup disabled"
            )
        else:
            self._startup_cb.blockSignals(True)
            self._startup_cb.setChecked(not checked)
            self._startup_cb.blockSignals(False)
            self.status_message.emit("Could not update startup registry")

    def _on_install_shortcuts(self) -> None:
        created = install_shortcuts(start_menu=True, desktop=True)
        if created:
            self.status_message.emit(f"Created {len(created)} Windows shortcut(s)")
        else:
            self.status_message.emit("Could not create shortcuts")

    def _on_open_data_dir(self) -> None:
        data_dir = get_app_data_dir()
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(data_dir))
            self.status_message.emit("Opened data folder")
        except Exception:
            self.status_message.emit(str(data_dir))

    def trigger_update_check(self, silent: bool = False) -> None:
        """Start a non-blocking GitHub Releases update check."""
        if (
            (self._upd_check_worker is not None and self._upd_check_worker.isRunning())
            or (self._upd_install_worker is not None and self._upd_install_worker.isRunning())
        ):
            return
        self._silent_update_check = bool(silent)
        self._check_upd_btn.setEnabled(False)
        if not silent:
            self._check_upd_btn.setText("Checking...")
            self._install_upd_btn.setVisible(False)
            self._upd_status_lbl.setText("Checking GitHub for the latest release...")
            self._upd_status_lbl.setVisible(True)

        worker = _UpdateCheckWorker(parent=self)
        worker.result_ready.connect(self._on_update_check_result)
        worker.finished.connect(self._on_update_check_done)
        self._upd_check_worker = worker
        worker.start()

    def _on_update_check_result(self, info: UpdateInfo) -> None:
        silent = self._silent_update_check
        self._pending_update = info if info.has_update else None
        if info.error:
            if not silent:
                self._upd_status_lbl.setText(info.error)
                self._upd_status_lbl.setVisible(True)
                self._install_upd_btn.setVisible(False)
                self.status_message.emit(info.error)
            return

        if info.has_update:
            notes = ""
            if info.release_notes:
                first_line = next(
                    (ln.strip("#* -").strip() for ln in info.release_notes.splitlines() if ln.strip()),
                    "",
                )
                if first_line:
                    notes = f"\n{first_line[:110]}"
            self._upd_status_lbl.setText(
                f"Update available: v{info.latest_version} (you have v{info.current_version}){notes}"
            )
            self._upd_status_lbl.setVisible(True)
            self._install_upd_btn.setText(f"Update to v{info.latest_version}")
            self._install_upd_btn.setEnabled(True)
            self._install_upd_btn.setVisible(True)
            self.update_available.emit(info.latest_version)
            if not silent:
                self.status_message.emit(f"Update available: v{info.latest_version}")
        else:
            self.update_available.emit("")
            if not silent:
                self._upd_status_lbl.setText(f"You're up to date (v{info.current_version}).")
                self._upd_status_lbl.setVisible(True)
                self._install_upd_btn.setVisible(False)
                self.status_message.emit(f"LyricsLarper is up to date (v{info.current_version})")

    def _on_update_check_done(self) -> None:
        self._upd_check_worker = None
        self._check_upd_btn.setEnabled(True)
        self._check_upd_btn.setText("Check Updates")

    def _on_install_update(self) -> None:
        if self._pending_update is None:
            return
        if self._upd_install_worker is not None and self._upd_install_worker.isRunning():
            return
        info = self._pending_update
        self._check_upd_btn.setEnabled(False)
        self._install_upd_btn.setEnabled(False)
        self._upd_bar.setValue(0)
        self._upd_bar.setVisible(True)
        self._upd_status_lbl.setText(f"Downloading v{info.latest_version}...")
        self._upd_status_lbl.setVisible(True)

        worker = _UpdateInstallWorker(info, parent=self)
        worker.progress_changed.connect(self._on_update_install_progress)
        worker.completed.connect(self._on_update_install_completed)
        worker.finished.connect(self._on_update_install_done)
        self._upd_install_worker = worker
        worker.start()

    def _on_update_install_progress(self, frac: float, message: str) -> None:
        self._upd_bar.setValue(int(round(max(0.0, min(1.0, frac)) * 100)))
        self._upd_status_lbl.setText(message)

    def _on_update_install_completed(self, ok: bool, message: str) -> None:
        self._upd_bar.setVisible(False)
        if not ok and message == "frozen" and self._pending_update is not None:
            url = (
                self._pending_update.exe_download_url
                or self._pending_update.release_url
                or GITHUB_URL
            )
            webbrowser.open(url)
            self._upd_status_lbl.setText("Opened download link for the new standalone Windows build.")
            self.status_message.emit("Opened standalone release download")
            return
        if ok and message == "restarting_frozen":
            self._install_upd_btn.setVisible(False)
            self._upd_status_lbl.setText("Installing update & restarting LyricsLarper...")
            self.status_message.emit("Installing update & restarting...")
            self.quit_for_update_requested.emit()
            return
        self._upd_status_lbl.setText(message)
        self.status_message.emit(message)
        if ok:
            self._install_upd_btn.setVisible(False)
            self.relaunch_requested.emit()

    def _on_update_install_done(self) -> None:
        self._upd_install_worker = None
        self._check_upd_btn.setEnabled(True)
        self._install_upd_btn.setEnabled(True)

    def _on_open_github(self) -> None:
        target = (
            self._pending_update.release_url
            if self._pending_update is not None and self._pending_update.release_url
            else GITHUB_URL
        )
        webbrowser.open(target)
        self.status_message.emit("Opened GitHub")

    def shutdown(self) -> None:
        for worker in (self._dl_worker, self._upd_check_worker, self._upd_install_worker):
            if worker is not None and worker.isRunning():
                worker.wait(1000)
