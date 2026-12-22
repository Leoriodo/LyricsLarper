"""LyricsLarper application entrypoint (pythonw.exe & PyInstaller frozen-exe safe)."""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

# Cap OpenBLAS/OMP thread pools before numpy loads (~700 MB less private commit & ~20 fewer idle threads)
for _env_key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_env_key, "2")

from . import (
    APP_NAME,
    APP_VERSION,
    DEFAULT_CAPTURE_SECONDS,
    DEFAULT_CLICKTHROUGH_HOTKEY,
    DEFAULT_HOTKEY,
)
from .history import get_app_data_dir

SINGLE_INSTANCE_SERVER_NAME = "LyricsLarper_SingleInstance_v1"
WINDOWS_APP_USER_MODEL_ID = "LyricsLarper.DesktopApp.1"


def _set_windows_app_id(app_id: str = WINDOWS_APP_USER_MODEL_ID) -> None:
    """Assign an explicit Windows AppUserModelID so Taskbar uses LyricsLarper's icon, not Python's."""
    if sys.platform != "win32":
        return
    try:
        from ctypes import wintypes

        fn = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        fn.argtypes = [wintypes.LPCWSTR]
        fn.restype = ctypes.c_long
        fn(app_id)
    except Exception:
        pass


def _ensure_safe_stdio() -> None:
    """Guarantee sys.stdout and sys.stderr are writable even under pythonw.exe / frozen windowed exe."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _configure_logging(debug: bool = False) -> Path:
    log_dir = get_app_data_dir() / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "lyricslarper.log"
    except OSError:
        log_path = Path(tempfile.gettempdir()) / "lyricslarper.log"

    handlers: list[logging.Handler] = []
    try:
        handlers.append(
            RotatingFileHandler(
                log_path,
                maxBytes=1_048_576,  # 1 MB per log file
                backupCount=2,
                encoding="utf-8",
            )
        )
    except OSError:
        pass

    # Attach console handler only if a real console stream exists
    if sys.stderr is not None and getattr(sys.stderr, "name", "") != os.devnull:
        handlers.append(logging.StreamHandler(sys.stderr))

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers or [logging.NullHandler()],
    )
    return log_path


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Live desktop audio song identifier & synced karaoke lyrics.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Launch with a mock track and timed lyrics to preview UI & animations.",
    )
    parser.add_argument(
        "--hotkey",
        default=None,
        help=f"Override global identify hotkey in pynput syntax (default: {DEFAULT_HOTKEY}).",
    )
    parser.add_argument(
        "--clickthrough-hotkey",
        default=None,
        help=(
            "Override global Click-Through toggle hotkey "
            f"(default: {DEFAULT_CLICKTHROUGH_HOTKEY})."
        ),
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help=f"Override audio capture duration in seconds (default: {DEFAULT_CAPTURE_SECONDS}).",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start silently hidden in the Windows system tray.",
    )
    parser.add_argument(
        "--allow-multiple",
        action="store_true",
        help="Bypass the single-instance check (useful for testing).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Verify imports, bundled assets, and MainWindow initialization, then exit 0.",
    )
    return parser.parse_args(argv)


def _try_wake_existing_instance(server_name: str = SINGLE_INSTANCE_SERVER_NAME) -> bool:
    """If another LyricsLarper instance is running, signal it to restore/focus and return True."""
    from PySide6.QtNetwork import QLocalSocket

    socket = QLocalSocket()
    socket.connectToServer(server_name)
    if socket.waitForConnected(250):
        socket.write(b"WAKE\n")
        socket.flush()
        socket.waitForBytesWritten(250)
        socket.disconnectFromServer()
        return True
    return False


def _start_single_instance_server(
    on_wake,
    server_name: str = SINGLE_INSTANCE_SERVER_NAME,
) -> Optional[object]:
    """Listen on a local IPC socket so secondary launches focus this window."""
    from PySide6.QtNetwork import QLocalServer

    # Clean up stale socket left behind by a hard crash
    QLocalServer.removeServer(server_name)
    server = QLocalServer()
    if not server.listen(server_name):
        logging.getLogger(__name__).warning(
            "Single-instance server failed to listen: %s", server.errorString()
        )
        return None

    def _handle_new_connection() -> None:
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is None:
                continue
            conn.waitForReadyRead(200)
            _ = bytes(conn.readAll())
            conn.disconnectFromServer()
            conn.deleteLater()
            on_wake()

    server.newConnection.connect(_handle_new_connection)
    return server


def main(argv: list[str] | None = None) -> int:
    _ensure_safe_stdio()
    _set_windows_app_id()

    args = parse_args(sys.argv[1:] if argv is None else argv)
    _configure_logging(debug=args.debug)

    from PySide6.QtWidgets import QApplication
    from .ui.main_window import MainWindow, create_tray_icon

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setWindowIcon(create_tray_icon(listening=False))
    # Keep running when minimized to system tray
    app.setQuitOnLastWindowClosed(False)

    if args.smoke_test:
        window = MainWindow(demo_mode=False, start_minimized=True)
        assert window._base_qss, "styles.qss failed to load"
        assert not create_tray_icon(listening=False).isNull(), "idle icon failed to load"
        window._quitting = True
        window._shutdown_resources()
        return 0

    if not args.allow_multiple and not args.demo:
        if _try_wake_existing_instance():
            return 0

    window = MainWindow(
        hotkey_override=args.hotkey,
        clickthrough_hotkey_override=args.clickthrough_hotkey,
        duration_override=args.duration,
        demo_mode=bool(args.demo),
        start_minimized=bool(args.minimized),
    )

    instance_server = None
    if not args.allow_multiple and not args.demo:
        instance_server = _start_single_instance_server(window.restore_and_focus)
        app.aboutToQuit.connect(
            lambda: instance_server.close() if instance_server is not None else None
        )

    app._main_window = window  # type: ignore[attr-defined]
    app._instance_server = instance_server  # type: ignore[attr-defined]
    return app.exec()
