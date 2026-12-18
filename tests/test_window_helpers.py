"""Unit tests for Win32 hit-testing geometry and hotkey configuration helpers."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.hotkey import GlobalHotkeyBridge
from lyricslarper.ui.win32_window import (
    HTBOTTOM,
    HTBOTTOMLEFT,
    HTBOTTOMRIGHT,
    HTLEFT,
    HTRIGHT,
    HTTOP,
    HTTOPLEFT,
    HTTOPRIGHT,
    compute_resize_hittest,
    extract_signed_lparam_xy,
)


def _pack_lparam(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


class TestWin32HitTestGeometry:
    def test_extract_signed_lparam_positive_and_negative_monitors(self) -> None:
        assert extract_signed_lparam_xy(_pack_lparam(420, 180)) == (420, 180)
        # Secondary monitor placed left/above primary has negative coordinates
        assert extract_signed_lparam_xy(_pack_lparam(-1280, -320)) == (-1280, -320)
        assert extract_signed_lparam_xy(_pack_lparam(-1, 0)) == (-1, 0)

    def test_compute_resize_hittest_all_edges_and_corners(self) -> None:
        left, top, right, bottom, border = 100, 200, 550, 780, 8

        # Corners
        assert compute_resize_hittest(102, 202, left, top, right, bottom, border) == HTTOPLEFT
        assert compute_resize_hittest(548, 203, left, top, right, bottom, border) == HTTOPRIGHT
        assert compute_resize_hittest(103, 775, left, top, right, bottom, border) == HTBOTTOMLEFT
        assert compute_resize_hittest(545, 776, left, top, right, bottom, border) == HTBOTTOMRIGHT

        # Edges
        assert compute_resize_hittest(102, 400, left, top, right, bottom, border) == HTLEFT
        assert compute_resize_hittest(546, 400, left, top, right, bottom, border) == HTRIGHT
        assert compute_resize_hittest(300, 202, left, top, right, bottom, border) == HTTOP
        assert compute_resize_hittest(300, 775, left, top, right, bottom, border) == HTBOTTOM

        # Interior returns None
        assert compute_resize_hittest(300, 400, left, top, right, bottom, border) is None
        # Outside window bounds returns None
        assert compute_resize_hittest(50, 400, left, top, right, bottom, border) is None
        assert compute_resize_hittest(300, 900, left, top, right, bottom, border) is None

    def test_compute_resize_hittest_on_negative_coordinate_monitor(self) -> None:
        left, top, right, bottom, border = -1000, -500, -500, 100, 10
        assert compute_resize_hittest(-995, -495, left, top, right, bottom, border) == HTTOPLEFT
        assert compute_resize_hittest(-505, 95, left, top, right, bottom, border) == HTBOTTOMRIGHT
        assert compute_resize_hittest(-750, -200, left, top, right, bottom, border) is None


class TestHotkeyHelpers:
    def test_human_readable_formatting(self) -> None:
        assert GlobalHotkeyBridge.human_readable("<ctrl>+<alt>+s") == "Ctrl+Alt+S"
        assert GlobalHotkeyBridge.human_readable("<ctrl>+<alt>+t") == "Ctrl+Alt+T"
        assert GlobalHotkeyBridge.human_readable("<ctrl>+<shift>+l") == "Ctrl+Shift+L"
        assert GlobalHotkeyBridge.human_readable(None) == ""
