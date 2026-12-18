"""Scrollable Song Identification History Log panel."""

from __future__ import annotations

import webbrowser
from typing import Optional

import pyperclip
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..history import HistoryEntry, HistoryStore
from ..lyrics import build_music_search_urls


class HistoryItemCard(QFrame):
    """A single compact glassmorphic card representing one identified track."""

    open_lyrics_requested = Signal(object)  # HistoryEntry
    copy_requested = Signal(str)
    delete_requested = Signal(int)  # original index in full list

    def __init__(
        self,
        entry: HistoryEntry,
        original_index: int,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("HistoryCard")
        self._entry = entry
        self._original_index = original_index

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)

        title_lbl = QLabel(entry.title or "Unknown Title", self)
        title_lbl.setObjectName("HistoryItemTitle")
        title_lbl.setWordWrap(False)
        top_row.addWidget(title_lbl, 1)

        time_lbl = QLabel(entry.formatted_time, self)
        time_lbl.setObjectName("HistoryItemTime")
        top_row.addWidget(time_lbl)

        layout.addLayout(top_row)

        artist_text = entry.artist or "Unknown Artist"
        if entry.album:
            artist_text = f"{artist_text}  •  {entry.album}"
        meta_lbl = QLabel(artist_text, self)
        meta_lbl.setObjectName("HistoryItemMeta")
        meta_lbl.setWordWrap(False)
        layout.addWidget(meta_lbl)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(6)

        src_label = (
            "Demo"
            if entry.source == "demo"
            else ("App" if entry.source in ("process", "discord") else "System")
        )
        src_badge = QLabel(src_label, self)
        src_badge.setObjectName("HistorySourceBadge")
        btn_row.addWidget(src_badge)

        btn_row.addStretch(1)

        copy_btn = QPushButton("Copy", self)
        copy_btn.setObjectName("HistoryMiniBtn")
        copy_btn.clicked.connect(self._on_copy)
        btn_row.addWidget(copy_btn)

        search_urls = build_music_search_urls(entry.to_track_info())
        sp_btn = QPushButton("Spotify", self)
        sp_btn.setObjectName("HistoryMiniBtn")
        sp_btn.setToolTip("Search on Spotify")
        sp_btn.clicked.connect(lambda: webbrowser.open(search_urls["spotify"]))
        btn_row.addWidget(sp_btn)

        yt_btn = QPushButton("YouTube", self)
        yt_btn.setObjectName("HistoryMiniBtn")
        yt_btn.setToolTip("Search on YouTube")
        yt_btn.clicked.connect(lambda: webbrowser.open(search_urls["youtube"]))
        btn_row.addWidget(yt_btn)

        if entry.share_url:
            open_btn = QPushButton("Shazam", self)
            open_btn.setObjectName("HistoryMiniBtn")
            open_btn.clicked.connect(lambda: webbrowser.open(entry.share_url))
            btn_row.addWidget(open_btn)

        lyrics_btn = QPushButton("Lyrics", self)
        lyrics_btn.setObjectName("HistoryMiniBtn")
        lyrics_btn.setToolTip("Load lyrics for this track")
        lyrics_btn.clicked.connect(lambda: self.open_lyrics_requested.emit(self._entry))
        btn_row.addWidget(lyrics_btn)

        del_btn = QPushButton("✕", self)
        del_btn.setObjectName("HistoryDeleteBtn")
        del_btn.setFixedWidth(24)
        del_btn.setToolTip("Remove from history")
        del_btn.clicked.connect(lambda: self.delete_requested.emit(self._original_index))
        btn_row.addWidget(del_btn)

        layout.addLayout(btn_row)

    def _on_copy(self) -> None:
        try:
            pyperclip.copy(self._entry.display_name)
        except Exception:
            pass
        self.copy_requested.emit(self._entry.display_name)


class HistoryPanel(QWidget):
    """View for browsing, searching, re-opening, and clearing song identification history."""

    back_requested = Signal()
    load_entry_lyrics = Signal(object)  # HistoryEntry
    clear_requested = Signal()
    delete_entry_requested = Signal(int)
    status_message = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._entries: list[HistoryEntry] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 2, 0, 2)
        root.setSpacing(8)

        # Header row
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        self._title_label = QLabel("Song History (0)", self)
        self._title_label.setObjectName("PanelHeading")
        header.addWidget(self._title_label, 1)

        self._clear_btn = QPushButton("Clear All", self)
        self._clear_btn.setObjectName("ActionBtn")
        self._clear_btn.clicked.connect(self.clear_requested.emit)
        header.addWidget(self._clear_btn)

        back_btn = QPushButton("Lyrics", self)
        back_btn.setObjectName("ActionBtn")
        back_btn.setToolTip("Return to live lyrics view")
        back_btn.clicked.connect(self.back_requested.emit)
        header.addWidget(back_btn)

        root.addLayout(header)

        # Search input
        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("HistorySearchInput")
        self._search_input.setPlaceholderText("Filter by title, artist, album, or source...")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.textChanged.connect(self._render_entries)
        root.addWidget(self._search_input)

        # Scrollable cards area
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("LyricsScrollArea")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._list_container = QWidget(self._scroll)
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setContentsMargins(0, 2, 4, 4)
        self._list_layout.setSpacing(6)
        self._list_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._scroll.setWidget(self._list_container)

        root.addWidget(self._scroll, 1)

        self._render_entries()

    def set_entries(self, entries: list[HistoryEntry]) -> None:
        self._entries = list(entries)
        self._title_label.setText(f"Song History ({len(self._entries)})")
        self._clear_btn.setEnabled(bool(self._entries))
        self._render_entries()

    def _render_entries(self) -> None:
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        query = self._search_input.text()
        filtered = HistoryStore.filter_entries(self._entries, query)

        if not filtered:
            msg = (
                "No matching songs found."
                if query.strip()
                else "No songs identified yet.\nPress Ctrl+Alt+S while music is playing."
            )
            empty_lbl = QLabel(msg, self._list_container)
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setWordWrap(True)
            empty_lbl.setStyleSheet(
                "color: rgba(203, 213, 225, 0.65); font-size: 13px; padding: 36px 12px;"
            )
            self._list_layout.addWidget(empty_lbl)
            return

        # Map each filtered entry back to its index in self._entries
        entry_indices = {id(entry): idx for idx, entry in enumerate(self._entries)}
        for entry in filtered:
            orig_idx = entry_indices.get(id(entry), -1)
            card = HistoryItemCard(entry, orig_idx, self._list_container)
            card.open_lyrics_requested.connect(self.load_entry_lyrics.emit)
            card.copy_requested.connect(
                lambda name: self.status_message.emit(f"Copied: {name}")
            )
            card.delete_requested.connect(self.delete_entry_requested.emit)
            self._list_layout.addWidget(card)
