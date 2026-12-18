"""Silent Windows Toast notifications with cover art thumbnail and Copy/Open/Lyrics actions."""

from __future__ import annotations

import logging
import webbrowser
from pathlib import Path
from typing import Optional

import pyperclip
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QSystemTrayIcon

from . import APP_NAME
from .history import get_app_data_dir
from .models import TrackInfo

logger = logging.getLogger(__name__)


def _save_toast_cover_thumbnail(cover_art_bytes: bytes) -> Optional[Path]:
    """Write cover art bytes as a small PNG file for Windows Toast AppLogo display."""
    if not cover_art_bytes:
        return None
    try:
        import io
        from PIL import Image

        cache_dir = get_app_data_dir() / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_path = cache_dir / "toast_cover.png"

        img = Image.open(io.BytesIO(cover_art_bytes)).convert("RGBA")
        img.thumbnail((128, 128), Image.Resampling.LANCZOS)
        img.save(out_path, format="PNG")
        return out_path
    except Exception as exc:
        logger.debug("Could not prepare toast cover thumbnail: %s", exc)
        return None


class SongNotifier(QObject):
    """Sends silent native Windows toasts when LyricsLarper is minimized/hidden."""

    open_lyrics_requested = Signal()

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._toaster = None
        self._init_toaster()

    def _init_toaster(self) -> None:
        try:
            from windows_toasts import InteractableWindowsToaster

            self._toaster = InteractableWindowsToaster(applicationText=APP_NAME)
        except Exception as exc:
            logger.warning("windows-toasts initialization failed: %s", exc)
            self._toaster = None

    def notify_track(
        self,
        track: TrackInfo,
        tray_icon: Optional[QSystemTrayIcon] = None,
        cover_art_bytes: Optional[bytes] = None,
    ) -> bool:
        """Show a silent interactive toast for ``track``, falling back to tray balloon."""
        if self._toaster is not None:
            try:
                from windows_toasts import (
                    AudioSource,
                    Toast,
                    ToastActivatedEventArgs,
                    ToastAudio,
                    ToastButton,
                    ToastDisplayImage,
                    ToastImagePosition,
                )

                toast = Toast()
                subtitle = track.artist
                if track.album:
                    subtitle = f"{track.artist} — {track.album}" if track.artist else track.album
                toast.text_fields = [track.title, subtitle]
                toast.audio = ToastAudio(AudioSource.Default, silent=True)

                if cover_art_bytes:
                    thumb_path = _save_toast_cover_thumbnail(cover_art_bytes)
                    if thumb_path is not None and thumb_path.exists():
                        try:
                            toast.AddImage(
                                ToastDisplayImage.fromPath(
                                    str(thumb_path),
                                    position=ToastImagePosition.AppLogo,
                                )
                            )
                        except Exception as exc:
                            logger.debug("Toast thumbnail attach skipped: %s", exc)

                actions = [
                    ToastButton("Copy Track", arguments="copy"),
                ]
                if track.share_url:
                    actions.append(ToastButton("Open Link", arguments="open_link"))
                actions.append(ToastButton("Open Lyrics", arguments="open_lyrics"))
                toast.actions = actions

                def _on_activated(args: ToastActivatedEventArgs) -> None:
                    action = (args.arguments or "").strip()
                    if action == "copy":
                        try:
                            pyperclip.copy(track.display_name)
                        except Exception as exc:
                            logger.debug("Clipboard copy failed: %s", exc)
                    elif action == "open_link" and track.share_url:
                        try:
                            webbrowser.open(track.share_url)
                        except Exception as exc:
                            logger.debug("Open link failed: %s", exc)
                    else:
                        # Clicking "Open Lyrics" or the toast body opens/focuses the UI
                        self.open_lyrics_requested.emit()

                toast.on_activated = _on_activated
                self._toaster.show_toast(toast)
                return True
            except Exception as exc:
                logger.warning("Failed to display Windows toast: %s", exc)

        # Graceful fallback via Qt tray notification
        if tray_icon is not None and tray_icon.isVisible():
            try:
                tray_icon.showMessage(
                    f"{APP_NAME} — Track Identified",
                    track.display_name,
                    QSystemTrayIcon.MessageIcon.Information,
                    4500,
                )
                return True
            except Exception as exc:
                logger.debug("Tray balloon fallback failed: %s", exc)
        return False
