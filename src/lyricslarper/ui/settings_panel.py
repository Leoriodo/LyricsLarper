"""In-app Settings panel (Hotkeys, Capture, Free Vocal AI Fallback, Auto-Spot, SMTC, Windows)."""

from __future__ import annotations

import os
import sys
import webbrowser
from typing import Optional

from PySide6.QtCore import QEvent, QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .. import APP_VERSION, GITHUB_URL
from ..game_profiles import compute_overlay_preset_position, list_running_windowed_apps
from ..history import get_app_data_dir
from ..media_sync import is_smtc_available
from ..settings import AppSettings, GameOverlayProfile
from ..shortcuts import install_shortcuts, is_startup_enabled, set_startup_enabled
from ..updater import UpdateInfo, check_for_updates, download_and_apply_update
from ..vocal_fallback import download_whisper_model, is_model_downloaded, is_whisper_available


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


class _IgnoreWheelFilter(QObject):
    """Prevents mouse-wheel scrolling from accidentally changing combos or sliders inside a scroll area."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel:
            event.ignore()
            return True
        return super().eventFilter(watched, event)


class SettingsPanel(QWidget):
    """Interactive General Settings view inside MainWindow."""

    settings_changed = Signal(object)  # AppSettings
    hotkeys_apply_requested = Signal(dict)  # {identify, clickthrough, overlay, pause, nudge_back, nudge_fwd}
    back_requested = Signal()
    switch_to_theme = Signal()
    status_message = Signal(str)
    relaunch_requested = Signal()
    update_available = Signal(str)  # latest version string, or "" when up to date

    _MODEL_CHOICES: list[tuple[str, str]] = [
        ("tiny", "Tiny — Fastest (~75 MB one-time download)"),
        ("base", "Base — Balanced (~145 MB one-time download)"),
        ("small", "Small — Highest accuracy (~480 MB, Recommended)"),
    ]

    def __init__(
        self,
        initial_settings: AppSettings,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._settings = initial_settings.normalized()
        self._no_wheel_filter = _IgnoreWheelFilter(self)
        self._dl_worker: Optional[_ModelDownloadWorker] = None
        self._upd_check_worker: Optional[_UpdateCheckWorker] = None
        self._upd_install_worker: Optional[_UpdateInstallWorker] = None
        self._pending_update: Optional[UpdateInfo] = None
        self._silent_update_check: bool = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 2, 0, 2)
        root.setSpacing(8)

        # Header with Theme switcher
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        heading = QLabel("Settings", self)
        heading.setObjectName("PanelHeading")
        header.addWidget(heading)

        theme_btn = QPushButton("Theme & Colors", self)
        theme_btn.setObjectName("HistoryMiniBtn")
        theme_btn.clicked.connect(self.switch_to_theme.emit)
        header.addWidget(theme_btn)

        header.addStretch(1)

        done_btn = QPushButton("Done", self)
        done_btn.setObjectName("ActionBtn")
        done_btn.clicked.connect(self.back_requested.emit)
        header.addWidget(done_btn)

        root.addLayout(header)

        scroll = QScrollArea(self)
        scroll.setObjectName("LyricsScrollArea")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body = QWidget(scroll)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(2, 4, 6, 8)
        layout.setSpacing(12)

        # 1. Free Local Vocal AI Fallback (for Discord bots / Opus audio)
        ai_header = QHBoxLayout()
        ai_lbl = QLabel("Discord Fallback — Free Local Vocal AI", body)
        ai_lbl.setObjectName("SettingSectionLabel")
        ai_header.addWidget(ai_lbl)
        ai_header.addStretch(1)
        self._ai_badge = QLabel("", body)
        self._ai_badge.setObjectName("SettingHintLabel")
        ai_header.addWidget(self._ai_badge)
        layout.addLayout(ai_header)

        ai_hint = QLabel(
            "When Shazam misses on Discord voice bots, LyricsLarper listens to the sung lyrics "
            "offline with local AI (zero accounts, zero API keys) and auto-syncs the karaoke clock.",
            body,
        )
        ai_hint.setObjectName("SettingHintLabel")
        ai_hint.setWordWrap(True)
        layout.addWidget(ai_hint)

        whisper_ok = is_whisper_available()
        self._vocal_cb = QCheckBox(
            "Enable free local Vocal-to-Lyrics fallback when Shazam misses", body
        )
        self._vocal_cb.setObjectName("ThemeCheckBox")
        self._vocal_cb.setEnabled(whisper_ok)
        if not whisper_ok:
            self._vocal_cb.setToolTip("Requires faster-whisper installed in .venv")
        self._vocal_cb.toggled.connect(self._on_vocal_toggled)
        layout.addWidget(self._vocal_cb)

        model_row = QHBoxLayout()
        model_row.setSpacing(6)
        model_tag = QLabel("AI Model:", body)
        model_tag.setFixedWidth(90)
        model_row.addWidget(model_tag)
        self._model_combo = QComboBox(body)
        self._model_combo.setObjectName("SettingsCombo")
        self._model_combo.setEnabled(whisper_ok)
        for key, label in self._MODEL_CHOICES:
            self._model_combo.addItem(label, key)
        self._model_combo.currentIndexChanged.connect(self._on_model_changed)
        self._model_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._model_combo.installEventFilter(self._no_wheel_filter)
        model_row.addWidget(self._model_combo, 1)

        self._dl_model_btn = QPushButton("Download", body)
        self._dl_model_btn.setObjectName("HistoryMiniBtn")
        self._dl_model_btn.setToolTip("Download this local AI model now")
        self._dl_model_btn.setVisible(False)
        self._dl_model_btn.clicked.connect(self._on_download_model)
        model_row.addWidget(self._dl_model_btn)
        layout.addLayout(model_row)

        self._dl_box = QWidget(body)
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
        layout.addWidget(self._dl_box)

        # 2. Global Hotkeys
        hk_lbl = QLabel("Global Hotkeys (pynput format)", body)
        hk_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(hk_lbl)

        id_row = QHBoxLayout()
        id_row.setSpacing(6)
        id_tag = QLabel("Identify:", body)
        id_tag.setFixedWidth(90)
        id_row.addWidget(id_tag)
        self._identify_hk_edit = QLineEdit(body)
        self._identify_hk_edit.setObjectName("HistorySearchInput")
        self._identify_hk_edit.setPlaceholderText("<ctrl>+<alt>+s")
        id_row.addWidget(self._identify_hk_edit, 1)
        layout.addLayout(id_row)

        ct_row = QHBoxLayout()
        ct_row.setSpacing(6)
        ct_tag = QLabel("Click-Through:", body)
        ct_tag.setFixedWidth(96)
        ct_row.addWidget(ct_tag)
        self._clickthrough_hk_edit = QLineEdit(body)
        self._clickthrough_hk_edit.setObjectName("HistorySearchInput")
        self._clickthrough_hk_edit.setPlaceholderText("<ctrl>+<alt>+t")
        ct_row.addWidget(self._clickthrough_hk_edit, 1)
        layout.addLayout(ct_row)

        def _make_opt_hk_row(label: str, placeholder: str) -> QLineEdit:
            row = QHBoxLayout()
            row.setSpacing(6)
            tag = QLabel(label, body)
            tag.setFixedWidth(96)
            row.addWidget(tag)
            edit = QLineEdit(body)
            edit.setObjectName("HistorySearchInput")
            edit.setPlaceholderText(placeholder)
            row.addWidget(edit, 1)
            layout.addLayout(row)
            return edit

        self._overlay_hk_edit = _make_opt_hk_row("Overlay Mode:", "Optional (e.g. <ctrl>+<alt>+o)")
        self._pause_hk_edit = _make_opt_hk_row("Play / Pause:", "Optional (e.g. <ctrl>+<alt>+p)")
        self._nudge_back_hk_edit = _make_opt_hk_row("Nudge -0.5s:", "Optional (e.g. <ctrl>+<alt>+[)")
        self._nudge_fwd_hk_edit = _make_opt_hk_row("Nudge +0.5s:", "Optional (e.g. <ctrl>+<alt>+])")

        apply_hk_row = QHBoxLayout()
        apply_hk_row.addStretch(1)
        apply_hk_btn = QPushButton("Apply Hotkeys", body)
        apply_hk_btn.setObjectName("ActionBtn")
        apply_hk_btn.clicked.connect(self._on_apply_hotkeys)
        apply_hk_row.addWidget(apply_hk_btn)
        layout.addLayout(apply_hk_row)

        # 3. Capture Duration
        dur_header = QHBoxLayout()
        dur_lbl = QLabel("Audio Capture Window", body)
        dur_lbl.setObjectName("SettingSectionLabel")
        dur_header.addWidget(dur_lbl)
        dur_header.addStretch(1)
        self._dur_val_lbl = QLabel("6.5s", body)
        self._dur_val_lbl.setObjectName("SettingValueLabel")
        dur_header.addWidget(self._dur_val_lbl)
        layout.addLayout(dur_header)

        # Slider uses integer tenths of a second: 40..120 -> 4.0s..12.0s (step 5 = 0.5s)
        self._dur_slider = QSlider(Qt.Orientation.Horizontal, body)
        self._dur_slider.setRange(40, 120)
        self._dur_slider.setSingleStep(5)
        self._dur_slider.setPageStep(10)
        self._dur_slider.valueChanged.connect(self._on_duration_changed)
        self._dur_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._dur_slider.installEventFilter(self._no_wheel_filter)
        layout.addWidget(self._dur_slider)

        # 4. Smart Automation Toggles
        auto_lbl = QLabel("Playback & Automation", body)
        auto_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(auto_lbl)

        self._auto_spot_cb = QCheckBox("Auto-Spot Mode (re-identify next song automatically)", body)
        self._auto_spot_cb.setObjectName("ThemeCheckBox")
        self._auto_spot_cb.toggled.connect(self._on_auto_spot_toggled)
        layout.addWidget(self._auto_spot_cb)

        smtc_ok = is_smtc_available()
        self._smtc_cb = QCheckBox(
            "Auto-sync pause, seek & track skips with Windows Media (SMTC)", body
        )
        self._smtc_cb.setObjectName("ThemeCheckBox")
        self._smtc_cb.setEnabled(smtc_ok)
        if not smtc_ok:
            self._smtc_cb.setToolTip("Requires winrt-Windows.Media.Control on Windows")
        self._smtc_cb.toggled.connect(self._on_smtc_toggled)
        layout.addWidget(self._smtc_cb)

        # 4b. Per-Game Overlay Profiles
        gp_lbl = QLabel("Game Overlay Profiles", body)
        gp_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(gp_lbl)

        self._auto_game_overlay_cb = QCheckBox(
            "Auto-activate Overlay Mode when a profiled game is active", body
        )
        self._auto_game_overlay_cb.setObjectName("ThemeCheckBox")
        self._auto_game_overlay_cb.toggled.connect(self._on_auto_game_overlay_toggled)
        layout.addWidget(self._auto_game_overlay_cb)

        gp_hint = QLabel(
            "Set a custom overlay spot per game. While a game is active, toggle Click-Through off and drag the overlay to save its position automatically.",
            body,
        )
        gp_hint.setObjectName("ThemeSubtleHint")
        gp_hint.setWordWrap(True)
        layout.addWidget(gp_hint)

        gp_add_row1 = QHBoxLayout()
        gp_add_row1.setSpacing(6)
        self._gp_proc_combo = QComboBox(body)
        self._gp_proc_combo.setObjectName("ThemeCombo")
        self._gp_proc_combo.setEditable(True)
        self._gp_proc_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        if self._gp_proc_combo.lineEdit() is not None:
            self._gp_proc_combo.lineEdit().setPlaceholderText("Game .exe (e.g. VALORANT.exe, cs2.exe)")
        self._gp_proc_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._gp_proc_combo.installEventFilter(self._no_wheel_filter)
        gp_add_row1.addWidget(self._gp_proc_combo, 1)

        gp_refresh_btn = QPushButton("↻", body)
        gp_refresh_btn.setObjectName("ActionBtn")
        gp_refresh_btn.setFixedWidth(30)
        gp_refresh_btn.setToolTip("Refresh running games & apps")
        gp_refresh_btn.clicked.connect(self._refresh_running_games_combo)
        gp_add_row1.addWidget(gp_refresh_btn)
        layout.addLayout(gp_add_row1)

        gp_add_row2 = QHBoxLayout()
        gp_add_row2.setSpacing(6)
        self._gp_pos_combo = QComboBox(body)
        self._gp_pos_combo.setObjectName("ThemeCombo")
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

        self._gp_ghost_cb = QCheckBox("Ghost", body)
        self._gp_ghost_cb.setObjectName("ThemeCheckBox")
        self._gp_ghost_cb.setChecked(True)
        self._gp_ghost_cb.setToolTip("Auto-enable Click-Through Ghost Mode for this game")
        gp_add_row2.addWidget(self._gp_ghost_cb)

        gp_add_btn = QPushButton("+ Add", body)
        gp_add_btn.setObjectName("ActionBtn")
        gp_add_btn.clicked.connect(self._on_add_game_profile)
        gp_add_row2.addWidget(gp_add_btn)
        layout.addLayout(gp_add_row2)

        self._gp_list_container = QWidget(body)
        self._gp_list_layout = QVBoxLayout(self._gp_list_container)
        self._gp_list_layout.setContentsMargins(0, 2, 0, 2)
        self._gp_list_layout.setSpacing(6)
        layout.addWidget(self._gp_list_container)
        self._refresh_running_games_combo()

        # 5. Windows Integration
        win_lbl = QLabel("Windows Integration", body)
        win_lbl.setObjectName("SettingSectionLabel")
        layout.addWidget(win_lbl)

        self._startup_cb = QCheckBox("Launch LyricsLarper silently at Windows startup", body)
        self._startup_cb.setObjectName("ThemeCheckBox")
        self._startup_cb.setChecked(is_startup_enabled())
        self._startup_cb.toggled.connect(self._on_startup_toggled)
        layout.addWidget(self._startup_cb)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        shortcuts_btn = QPushButton("Install Start Menu & Desktop Shortcuts", body)
        shortcuts_btn.setObjectName("ActionBtn")
        shortcuts_btn.clicked.connect(self._on_install_shortcuts)
        btn_row.addWidget(shortcuts_btn)

        open_data_btn = QPushButton("Open Data / Logs", body)
        open_data_btn.setObjectName("ActionBtn")
        open_data_btn.clicked.connect(self._on_open_data_dir)
        btn_row.addWidget(open_data_btn)

        layout.addLayout(btn_row)

        # 6. Updates & About
        upd_header = QHBoxLayout()
        upd_header.setSpacing(6)
        upd_lbl = QLabel("Updates", body)
        upd_lbl.setObjectName("SettingSectionLabel")
        upd_header.addWidget(upd_lbl)

        self._ver_badge = QLabel(f"v{APP_VERSION}", body)
        self._ver_badge.setObjectName("HistorySourceBadge")
        upd_header.addWidget(self._ver_badge)
        upd_header.addStretch(1)
        layout.addLayout(upd_header)

        upd_btn_row = QHBoxLayout()
        upd_btn_row.setSpacing(8)

        self._check_upd_btn = QPushButton("Check for Updates", body)
        self._check_upd_btn.setObjectName("ActionBtn")
        self._check_upd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._check_upd_btn.clicked.connect(self.trigger_update_check)
        upd_btn_row.addWidget(self._check_upd_btn)

        self._install_upd_btn = QPushButton("Install Update", body)
        self._install_upd_btn.setObjectName("IdentifyBtn")
        self._install_upd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._install_upd_btn.setVisible(False)
        self._install_upd_btn.clicked.connect(self._on_install_update)
        upd_btn_row.addWidget(self._install_upd_btn)

        self._github_btn = QPushButton("GitHub", body)
        self._github_btn.setObjectName("ActionBtn")
        self._github_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._github_btn.setToolTip(GITHUB_URL)
        self._github_btn.clicked.connect(self._on_open_github)
        upd_btn_row.addWidget(self._github_btn)

        upd_btn_row.addStretch(1)
        layout.addLayout(upd_btn_row)

        self._upd_status_lbl = QLabel("", body)
        self._upd_status_lbl.setObjectName("SettingHintLabel")
        self._upd_status_lbl.setWordWrap(True)
        self._upd_status_lbl.setVisible(False)
        layout.addWidget(self._upd_status_lbl)

        self._upd_bar = QProgressBar(body)
        self._upd_bar.setObjectName("ModelDownloadBar")
        self._upd_bar.setRange(0, 100)
        self._upd_bar.setValue(0)
        self._upd_bar.setTextVisible(False)
        self._upd_bar.setVisible(False)
        layout.addWidget(self._upd_bar)

        layout.addStretch(1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self.set_settings(self._settings)

    def set_settings(self, settings: AppSettings) -> None:
        self._settings = settings.normalized()

        self._vocal_cb.blockSignals(True)
        self._vocal_cb.setChecked(self._settings.vocal_fallback_enabled)
        self._vocal_cb.blockSignals(False)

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
            self._ai_badge.setText("Disabled")
            self._dl_model_btn.setVisible(False)
            return
        downloading = self._dl_worker is not None and self._dl_worker.isRunning()
        if downloading:
            self._ai_badge.setText("Downloading...")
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
        self._ai_badge.setText("Downloading...")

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

    def _on_apply_hotkeys(self) -> None:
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
        # Snap to 0.5s increments for clean values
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
            empty = QLabel("No game profiles yet.", self._gp_list_container)
            empty.setObjectName("ThemeSubtleHint")
            self._gp_list_layout.addWidget(empty)
            return

        for prof in profiles:
            card = QFrame(self._gp_list_container)
            card.setObjectName("HistoryCard")
            row = QHBoxLayout(card)
            row.setContentsMargins(10, 6, 8, 6)
            row.setSpacing(6)

            meta = QLabel(
                f"<b>{prof.label}</b>  <span style='color:rgba(255,255,255,0.55);'>"
                f"{prof.process_name} • ({prof.overlay_x}, {prof.overlay_y})</span>",
                card,
            )
            meta.setTextFormat(Qt.TextFormat.RichText)
            row.addWidget(meta, 1)

            ghost_cb = QCheckBox("Ghost", card)
            ghost_cb.setObjectName("ThemeCheckBox")
            ghost_cb.setChecked(prof.click_through)
            ghost_cb.toggled.connect(
                lambda checked, pname=prof.process_name: self._on_toggle_profile_ghost(pname, checked)
            )
            row.addWidget(ghost_cb)

            snap_btn = QPushButton("Set Pos", card)
            snap_btn.setObjectName("ActionBtn")
            snap_btn.setToolTip("Save current Overlay position to this game")
            snap_btn.clicked.connect(
                lambda _=False, pname=prof.process_name: self._on_snap_profile_pos(pname)
            )
            row.addWidget(snap_btn)

            del_btn = QPushButton("×", card)
            del_btn.setObjectName("ActionBtn")
            del_btn.setFixedWidth(26)
            del_btn.setToolTip("Remove game profile")
            del_btn.clicked.connect(
                lambda _=False, pname=prof.process_name: self._on_delete_game_profile(pname)
            )
            row.addWidget(del_btn)

            self._gp_list_layout.addWidget(card)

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
        """Start a non-blocking GitHub Releases update check.

        When ``silent=True`` (used once on startup), errors and 'up to date' results do not
        interrupt the status bar — only an actual newer release lights up the Settings badge.
        """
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
        self._check_upd_btn.setText("Check for Updates")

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
