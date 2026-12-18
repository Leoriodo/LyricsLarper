"""Windows icon generator, auto-start registry helper, and Start Menu / Desktop shortcut installer."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw

from . import APP_NAME
from .history import get_app_data_dir

logger = logging.getLogger(__name__)

_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_LEGACY_APP_NAME = "SongSpotter"


def get_project_root() -> Path:
    """Resolve the LyricsLarper repository / installation root directory (PyInstaller-safe)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_launcher_paths() -> tuple[Path, Optional[Path]]:
    """Return ``(executable_path, optional_script_path)`` for shortcuts & startup.

    When bundled as a frozen ``.exe``, returns ``(LyricsLarper.exe, None)``.
    When running from source, returns ``(pythonw.exe, lyricslarper.pyw)``.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve(), None
    root = get_project_root()
    pyw_script = root / "lyricslarper.pyw"
    venv_pythonw = root / ".venv" / "Scripts" / "pythonw.exe"
    if venv_pythonw.exists():
        pythonw_exe = venv_pythonw
    else:
        curr = Path(sys.executable)
        candidate = curr.with_name("pythonw.exe")
        pythonw_exe = candidate if candidate.exists() else curr
    return pythonw_exe, pyw_script


def _get_bundled_icon_path(listening: bool = False) -> Path:
    filename = "icon_listening.png" if listening else "icon_idle.png"
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        frozen_candidate = Path(meipass) / "lyricslarper" / "ui" / "assets" / filename
        if frozen_candidate.exists():
            return frozen_candidate
    return Path(__file__).resolve().parent / "ui" / "assets" / filename


def render_app_icon_image(size: int = 256, listening: bool = False) -> Image.Image:
    """Return the LyricsLarper custom app icon at ``size``x``size`` RGBA."""
    asset_path = _get_bundled_icon_path(listening=listening)
    if asset_path.exists():
        try:
            with Image.open(asset_path) as loaded:
                rgba = loaded.convert("RGBA")
                if rgba.size != (size, size):
                    return rgba.resize((size, size), Image.Resampling.LANCZOS)
                return rgba.copy()
        except Exception as exc:
            logger.debug("Could not load bundled icon %s: %s", asset_path, exc)

    # Minimal fallback badge if asset PNGs are absent
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img, "RGBA")
    fill = (245, 130, 11, 255) if listening else (79, 70, 229, 255)
    pad = max(1, size // 24)
    draw.rounded_rectangle((pad, pad, size - pad, size - pad), radius=size // 4, fill=fill)
    return img


def generate_app_icon(output_path: Optional[Path] = None, force: bool = False) -> Path:
    """Generate a crisp multi-resolution Windows .ico badge for LyricsLarper.

    Skips re-encoding if an up-to-date ``.ico`` already exists on disk (faster startup).
    """
    ico_path = Path(output_path) if output_path is not None else (get_app_data_dir() / "lyricslarper.ico")
    ico_path.parent.mkdir(parents=True, exist_ok=True)

    if not force and ico_path.exists():
        try:
            asset = _get_bundled_icon_path(listening=False)
            ico_stat = ico_path.stat()
            if ico_stat.st_size > 1000 and (
                not asset.exists() or ico_stat.st_mtime >= asset.stat().st_mtime
            ):
                return ico_path
        except OSError:
            pass

    img = render_app_icon_image(size=256, listening=False)
    img.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return ico_path


def is_startup_enabled() -> bool:
    """Return True if LyricsLarper is registered to launch on Windows login."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            for name in (APP_NAME, _LEGACY_APP_NAME):
                try:
                    winreg.QueryValueEx(key, name)
                    return True
                except FileNotFoundError:
                    continue
            return False
    except Exception as exc:
        logger.debug("Startup registry check failed: %s", exc)
        return False


def set_startup_enabled(enabled: bool) -> bool:
    """Add or remove LyricsLarper from HKCU Run so it launches silently on Windows login."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            # Always clean up legacy SongSpotter Run entry so we never double-launch
            try:
                winreg.DeleteValue(key, _LEGACY_APP_NAME)
            except FileNotFoundError:
                pass
            if enabled:
                exe_path, pyw_script = get_launcher_paths()
                cmd = f'"{exe_path}" "{pyw_script}" --minimized' if pyw_script is not None else f'"{exe_path}" --minimized'
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception as exc:
        logger.warning("Failed to update Windows startup entry: %s", exc)
        return False


def _create_windows_lnk(
    shortcut_path: Path,
    target_exe: Path,
    arguments: str,
    working_dir: Path,
    icon_path: Path,
    description: str = "LyricsLarper — Live song recognition & synced lyrics",
) -> bool:
    if sys.platform != "win32":
        return False

    def _ps_escape(val: str) -> str:
        return val.replace("'", "''")

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{_ps_escape(str(shortcut_path))}'); "
        f"$sc.TargetPath = '{_ps_escape(str(target_exe))}'; "
        f"$sc.Arguments = '{_ps_escape(arguments)}'; "
        f"$sc.WorkingDirectory = '{_ps_escape(str(working_dir))}'; "
        f"$sc.IconLocation = '{_ps_escape(str(icon_path))},0'; "
        f"$sc.Description = '{_ps_escape(description)}'; "
        "$sc.Save()"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        shortcut_path.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=creation_flags,
        )
        return res.returncode == 0 and shortcut_path.exists()
    except Exception as exc:
        logger.warning("Failed to create shortcut %s: %s", shortcut_path, exc)
        return False


def _get_windows_desktop_dir() -> Path:
    """Resolve the real Windows Desktop folder (handles OneDrive folder redirection)."""
    if sys.platform == "win32":
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(260)
            # CSIDL_DESKTOPDIRECTORY = 0x0010
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / "Desktop"


def install_shortcuts(
    start_menu: bool = True,
    desktop: bool = True,
) -> list[Path]:
    """Create Windows Start Menu and/or Desktop .lnk shortcuts with the LyricsLarper icon."""
    exe_path, pyw_script = get_launcher_paths()
    root = get_project_root()
    ico_path = generate_app_icon(force=True)
    args = f'"{pyw_script}"' if pyw_script is not None else ""
    created: list[Path] = []

    if start_menu:
        appdata = os.environ.get("APPDATA")
        if appdata:
            sm_path = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{APP_NAME}.lnk"
            if _create_windows_lnk(sm_path, exe_path, args, root, ico_path):
                created.append(sm_path)

    if desktop:
        desk_path = _get_windows_desktop_dir() / f"{APP_NAME}.lnk"
        if _create_windows_lnk(desk_path, exe_path, args, root, ico_path):
            created.append(desk_path)

    return created
