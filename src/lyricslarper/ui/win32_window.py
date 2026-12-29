"""Windows 10/11 Win32 helpers for frameless Snap, edge resizing, maximize, and click-through."""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from typing import Optional

logger = logging.getLogger(__name__)

# Window messages
WM_SETCURSOR = 0x0020
WM_GETMINMAXINFO = 0x0024
WM_SETICON = 0x0080
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCMOUSEMOVE = 0x00A0
WM_NCLBUTTONDOWN = 0x00A1
WM_NCLBUTTONUP = 0x00A2
WM_EXITSIZEMOVE = 0x0232
WM_NCMOUSELEAVE = 0x02A2
WM_MOUSELEAVE = 0x02A3

ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
SM_CXICON = 11
SM_CYICON = 12
SM_CXSMICON = 49
SM_CYSMICON = 50

IDC_ARROW = 32512
IDC_IBEAM = 32513
IDC_HAND = 32649

TME_LEAVE = 0x00000002
TME_NONCLIENT = 0x00000010

# WM_NCHITTEST results
HTTRANSPARENT = -1
HTCLIENT = 1
HTCAPTION = 2
HTMAXBUTTON = 9
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17

# Window styles
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000

WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

# SetWindowPos flags
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2

# ShowWindow commands
SW_MAXIMIZE = 3
SW_RESTORE = 9

# MonitorFromWindow flag
MONITOR_DEFAULTTONEAREST = 2

# System metrics for maximized border padding
SM_CXSIZEFRAME = 32
SM_CYSIZEFRAME = 33
SM_CXPADDEDBORDER = 92

# Logical resize border width in DIPs (slim so edge buttons never collide)
DEFAULT_RESIZE_BORDER_DIP = 5

LONG_PTR = ctypes.c_ssize_t


class NCCALCSIZE_PARAMS(ctypes.Structure):
    """Win32 NCCALCSIZE_PARAMS structure used when WM_NCCALCSIZE has wParam == TRUE."""

    _fields_ = [
        ("rgrc", wintypes.RECT * 3),
        ("lppos", ctypes.c_void_p),
    ]


class MINMAXINFO(ctypes.Structure):
    """Win32 MINMAXINFO structure passed in WM_GETMINMAXINFO."""

    _fields_ = [
        ("ptReserved", wintypes.POINT),
        ("ptMaxSize", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("ptMinTrackSize", wintypes.POINT),
        ("ptMaxTrackSize", wintypes.POINT),
    ]


class MONITORINFO(ctypes.Structure):
    """Win32 MONITORINFO structure for querying monitor work area."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class TRACKMOUSEEVENT(ctypes.Structure):
    """Win32 TRACKMOUSEEVENT structure for reliable non-client hover leave detection."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


def set_win32_cursor(cursor_id: int = IDC_ARROW) -> bool:
    """Set the native Win32 cursor immediately (IDC_ARROW, IDC_HAND, IDC_IBEAM)."""
    user32 = _get_user32()
    if user32 is None:
        return False
    try:
        load_cursor = user32.LoadCursorW
        load_cursor.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        load_cursor.restype = wintypes.HANDLE

        set_cursor = user32.SetCursor
        set_cursor.argtypes = [wintypes.HANDLE]
        set_cursor.restype = wintypes.HANDLE

        h_cur = load_cursor(wintypes.HINSTANCE(0), ctypes.c_void_p(int(cursor_id)))
        if h_cur:
            set_cursor(h_cur)
            return True
    except Exception as exc:
        logger.debug("set_win32_cursor failed: %s", exc)
    return False


def set_arrow_cursor() -> bool:
    """Force the Win32 cursor back to the standard IDC_ARROW pointer immediately."""
    return set_win32_cursor(IDC_ARROW)


def track_nc_mouse_leave(hwnd: int) -> bool:
    """Ask Windows to send WM_NCMOUSELEAVE when the cursor exits non-client regions."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return False
    try:
        tme = TRACKMOUSEEVENT()
        tme.cbSize = ctypes.sizeof(TRACKMOUSEEVENT)
        tme.dwFlags = TME_LEAVE | TME_NONCLIENT
        tme.hwndTrack = wintypes.HWND(hwnd)
        tme.dwHoverTime = 0
        fn = user32.TrackMouseEvent
        fn.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
        fn.restype = wintypes.BOOL
        return bool(fn(ctypes.byref(tme)))
    except Exception:
        return False


def extract_signed_lparam_xy(lparam: int) -> tuple[int, int]:
    """Decode signed 16-bit screen (x, y) coordinates from a Win32 lParam.

    Uses signed 16-bit integers so negative coordinates on secondary monitors
    (to the left or above the primary display) are handled accurately.
    """
    x = ctypes.c_short(lparam & 0xFFFF).value
    y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
    return x, y


def compute_resize_hittest(
    x: int,
    y: int,
    left: int,
    top: int,
    right: int,
    bottom: int,
    border: int,
) -> Optional[int]:
    """Return the Win32 HT* resize edge/corner constant, or None if in the interior."""
    if border <= 0:
        return None
    if x < left or x > right or y < top or y > bottom:
        return None

    on_left = x < left + border
    on_right = x >= right - border
    on_top = y < top + border
    on_bottom = y >= bottom - border

    if on_top and on_left:
        return HTTOPLEFT
    if on_top and on_right:
        return HTTOPRIGHT
    if on_bottom and on_left:
        return HTBOTTOMLEFT
    if on_bottom and on_right:
        return HTBOTTOMRIGHT
    if on_left:
        return HTLEFT
    if on_right:
        return HTRIGHT
    if on_top:
        return HTTOP
    if on_bottom:
        return HTBOTTOM
    return None


def _get_user32():
    if sys.platform != "win32":
        return None
    return ctypes.windll.user32


def _get_window_long_ptr(user32, hwnd: int, index: int) -> int:
    fn = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    fn.argtypes = [wintypes.HWND, ctypes.c_int]
    fn.restype = LONG_PTR
    return int(fn(wintypes.HWND(hwnd), index))


def _set_window_long_ptr(user32, hwnd: int, index: int, value: int) -> int:
    fn = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    fn.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
    fn.restype = LONG_PTR
    return int(fn(wintypes.HWND(hwnd), index, LONG_PTR(value)))


def _refresh_window_frame(user32, hwnd: int) -> None:
    swp = user32.SetWindowPos
    swp.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    swp.restype = wintypes.BOOL
    swp(
        wintypes.HWND(hwnd),
        wintypes.HWND(0),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


def apply_window_ico(hwnd: int, ico_path: str) -> tuple[int, int]:
    """Load an .ico file via LoadImageW and apply ICON_BIG + ICON_SMALL directly to the HWND.

    Returns ``(hicon_big, hicon_small)`` handles (caller should keep them alive or destroy on exit).
    """
    user32 = _get_user32()
    if user32 is None or not hwnd or not ico_path:
        return (0, 0)
    try:
        load_img = user32.LoadImageW
        load_img.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        load_img.restype = wintypes.HANDLE

        send_msg = user32.SendMessageW
        send_msg.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        send_msg.restype = LONG_PTR

        big_w = int(user32.GetSystemMetrics(SM_CXICON)) or 32
        big_h = int(user32.GetSystemMetrics(SM_CYICON)) or 32
        sm_w = int(user32.GetSystemMetrics(SM_CXSMICON)) or 16
        sm_h = int(user32.GetSystemMetrics(SM_CYSMICON)) or 16

        h_big = int(load_img(None, ico_path, IMAGE_ICON, big_w, big_h, LR_LOADFROMFILE) or 0)
        h_small = int(load_img(None, ico_path, IMAGE_ICON, sm_w, sm_h, LR_LOADFROMFILE) or 0)

        if h_big:
            send_msg(wintypes.HWND(hwnd), WM_SETICON, ICON_BIG, h_big)
        if h_small:
            send_msg(wintypes.HWND(hwnd), WM_SETICON, ICON_SMALL, h_small)
        return (h_big, h_small)
    except Exception as exc:
        logger.debug("apply_window_ico failed: %s", exc)
        return (0, 0)


def destroy_hicons(handles: tuple[int, int]) -> None:
    """Release Win32 HICON handles allocated by :func:`apply_window_ico`."""
    user32 = _get_user32()
    if user32 is None:
        return
    try:
        fn = user32.DestroyIcon
        fn.argtypes = [wintypes.HICON]
        fn.restype = wintypes.BOOL
        for h in handles:
            if h:
                fn(wintypes.HICON(h))
    except Exception:
        pass


def set_topmost_style(hwnd: int, enabled: bool) -> bool:
    """Toggle HWND_TOPMOST / HWND_NOTOPMOST in-place without recreating the Win32 HWND."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return False
    try:
        swp = user32.SetWindowPos
        swp.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        swp.restype = wintypes.BOOL
        insert_after = wintypes.HWND(HWND_TOPMOST if enabled else HWND_NOTOPMOST)
        return bool(
            swp(
                wintypes.HWND(hwnd),
                insert_after,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        )
    except Exception as exc:
        logger.debug("Win32 topmost toggle failed: %s", exc)
        return False


def set_click_through_style(hwnd: int, enabled: bool) -> bool:
    """Toggle WS_EX_TRANSPARENT on Windows and flush frame changes only when the style changes."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return False
    try:
        style = _get_window_long_ptr(user32, hwnd, GWL_EXSTYLE)
        if enabled:
            new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            new_style = style & ~WS_EX_TRANSPARENT
        if new_style != style:
            _set_window_long_ptr(user32, hwnd, GWL_EXSTYLE, new_style)
            _refresh_window_frame(user32, hwnd)
        return True
    except Exception as exc:
        logger.debug("Win32 click-through toggle failed: %s", exc)
        return False


def apply_frameless_snap_style(hwnd: int, enable_snap_and_resize: bool) -> bool:
    """Enable or disable native Windows Snap & edge resizing styles on a frameless HWND."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return False
    try:
        style = _get_window_long_ptr(user32, hwnd, GWL_STYLE)
        snap_flags = WS_THICKFRAME | WS_CAPTION | WS_MAXIMIZEBOX | WS_MINIMIZEBOX | WS_SYSMENU
        if enable_snap_and_resize:
            new_style = style | snap_flags
        else:
            new_style = style & ~(WS_THICKFRAME | WS_CAPTION | WS_MAXIMIZEBOX)
        if new_style != style:
            _set_window_long_ptr(user32, hwnd, GWL_STYLE, new_style)
            _refresh_window_frame(user32, hwnd)
        return True
    except Exception as exc:
        logger.debug("Win32 snap style update failed: %s", exc)
        return False


def is_window_maximized(hwnd: int) -> bool:
    """Return True if the Win32 window is currently zoomed (maximized)."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return False
    try:
        is_zoomed = user32.IsZoomed
        is_zoomed.argtypes = [wintypes.HWND]
        is_zoomed.restype = wintypes.BOOL
        return bool(is_zoomed(wintypes.HWND(hwnd)))
    except Exception:
        return False


def show_window_maximize_toggle(hwnd: int, maximize: bool) -> bool:
    """Maximize or restore an HWND via native Win32 ShowWindow."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return False
    try:
        sw = user32.ShowWindow
        sw.argtypes = [wintypes.HWND, ctypes.c_int]
        sw.restype = wintypes.BOOL
        sw(wintypes.HWND(hwnd), SW_MAXIMIZE if maximize else SW_RESTORE)
        return True
    except Exception as exc:
        logger.debug("ShowWindow failed: %s", exc)
        return False


def get_window_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """Return (left, top, right, bottom) in physical screen coordinates."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return None
    try:
        rect = wintypes.RECT()
        get_rect = user32.GetWindowRect
        get_rect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        get_rect.restype = wintypes.BOOL
        if get_rect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception as exc:
        logger.debug("GetWindowRect failed: %s", exc)
    return None


def get_maximized_frame_padding_px(hwnd: int) -> tuple[int, int]:
    """Return (frame_x, frame_y) invisible resize overhang in physical pixels when maximized."""
    user32 = _get_user32()
    if user32 is None or not hwnd:
        return (0, 0)
    try:
        pad = int(user32.GetSystemMetrics(SM_CXPADDEDBORDER))
        fx = int(user32.GetSystemMetrics(SM_CXSIZEFRAME)) + pad
        fy = int(user32.GetSystemMetrics(SM_CYSIZEFRAME)) + pad
        return (max(0, fx), max(0, fy))
    except Exception:
        return (8, 8)


def handle_get_minmax_info(
    hwnd: int,
    lparam: int,
    min_width_px: int = 0,
    min_height_px: int = 0,
    max_width_px: int = 0,
    max_height_px: int = 0,
) -> bool:
    """Populate MINMAXINFO from the monitor work area so maximize & fixed overlay sizes behave cleanly."""
    user32 = _get_user32()
    if user32 is None or not hwnd or not lparam:
        return False
    try:
        mfw = user32.MonitorFromWindow
        mfw.argtypes = [wintypes.HWND, wintypes.DWORD]
        mfw.restype = wintypes.HMONITOR

        gmi = user32.GetMonitorInfoW
        gmi.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
        gmi.restype = wintypes.BOOL

        monitor = mfw(wintypes.HWND(hwnd), MONITOR_DEFAULTTONEAREST)
        if not monitor:
            return False

        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not gmi(monitor, ctypes.byref(info)):
            return False

        mmi = MINMAXINFO.from_address(lparam)
        work = info.rcWork
        mon = info.rcMonitor
        mmi.ptMaxPosition.x = int(work.left - mon.left)
        mmi.ptMaxPosition.y = int(work.top - mon.top)
        mmi.ptMaxSize.x = int(work.right - work.left)
        mmi.ptMaxSize.y = int(work.bottom - work.top)
        if min_width_px > 0:
            mmi.ptMinTrackSize.x = int(min_width_px)
        if min_height_px > 0:
            mmi.ptMinTrackSize.y = int(min_height_px)
        if max_width_px > 0:
            mmi.ptMaxTrackSize.x = int(max_width_px)
        if max_height_px > 0:
            mmi.ptMaxTrackSize.y = int(max_height_px)
        return True
    except Exception as exc:
        logger.debug("handle_get_minmax_info failed: %s", exc)
        return False
