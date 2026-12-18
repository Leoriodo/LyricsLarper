"""Manual LRCLIB lyrics version search & candidate picker panel."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QThread, Signal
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

from ..lyrics import LyricsCandidate, LyricsFetcher


class _CandidateSearchWorker(QThread):
    results_ready = Signal(list)

    def __init__(self, query: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._query = query

    def run(self) -> None:
        candidates = LyricsFetcher().search_candidates(title=self._query, artist="", limit=15)
        self.results_ready.emit(candidates)


class LyricsPickerPanel(QWidget):
    """Lets the user search LRCLIB and pick an alternate synced/plain lyrics version."""

    candidate_selected = Signal(object)  # LyricsCandidate
    back_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._worker: Optional[_CandidateSearchWorker] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 2, 0, 2)
        root.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        heading = QLabel("Search Song & Lyrics", self)
        heading.setObjectName("PanelHeading")
        header.addWidget(heading, 1)

        back_btn = QPushButton("Back", self)
        back_btn.setObjectName("ActionBtn")
        back_btn.clicked.connect(self.back_requested.emit)
        header.addWidget(back_btn)

        root.addLayout(header)

        search_row = QHBoxLayout()
        search_row.setSpacing(6)

        self._query_edit = QLineEdit(self)
        self._query_edit.setObjectName("HistorySearchInput")
        self._query_edit.setPlaceholderText("Type song title or artist (e.g. from Discord bot)...")
        self._query_edit.returnPressed.connect(self.run_search)
        search_row.addWidget(self._query_edit, 1)

        self._search_btn = QPushButton("Search", self)
        self._search_btn.setObjectName("ActionBtn")
        self._search_btn.clicked.connect(self.run_search)
        search_row.addWidget(self._search_btn)

        root.addLayout(search_row)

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
        self._show_placeholder("Enter a song or artist to browse alternate LRCLIB timings.")

    def open_for_query(self, query: str) -> None:
        self._query_edit.setText(query.strip())
        if query.strip():
            self.run_search()

    def run_search(self) -> None:
        query = self._query_edit.text().strip()
        if not query:
            return
        if self._worker is not None and self._worker.isRunning():
            return

        self._search_btn.setEnabled(False)
        self._show_placeholder(f"Searching LRCLIB for '{query}'...")

        worker = _CandidateSearchWorker(query, parent=self)
        worker.results_ready.connect(self._on_results)
        worker.finished.connect(self._on_worker_done)
        self._worker = worker
        worker.start()

    def _on_worker_done(self) -> None:
        self._search_btn.setEnabled(True)
        self._worker = None

    def _on_results(self, candidates: list[LyricsCandidate]) -> None:
        self._clear_list()
        if not candidates:
            self._show_placeholder("No lyrics candidates matched that query.")
            return

        for cand in candidates:
            btn = QPushButton(cand.summary_label, self._list_container)
            btn.setObjectName("HistoryMiniBtn")
            btn.setStyleSheet(
                """
                QPushButton {
                    text-align: left;
                    padding: 8px 10px;
                    border-radius: 9px;
                    font-size: 12px;
                }
                """
            )
            btn.clicked.connect(lambda _checked, c=cand: self.candidate_selected.emit(c))
            self._list_layout.addWidget(btn)

    def _show_placeholder(self, text: str) -> None:
        self._clear_list()
        lbl = QLabel(text, self._list_container)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color: rgba(203, 213, 225, 0.68); font-size: 12px; padding: 28px 10px;")
        self._list_layout.addWidget(lbl)

    def _clear_list(self) -> None:
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def shutdown(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(1000)
