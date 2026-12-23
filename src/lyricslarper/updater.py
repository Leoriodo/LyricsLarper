"""GitHub Releases update checker and safe 1-click in-app updater for LyricsLarper."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from . import APP_USER_AGENT, APP_VERSION, GITHUB_REPO, GITHUB_URL
from .shortcuts import get_project_root

logger = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"v?(\d+(?:\.\d+)*)", re.IGNORECASE)

# Only these top-level files/trees are updated from a release archive;
# .venv, .git, user data (%LOCALAPPDATA%), and local configs are NEVER touched.
_UPDATABLE_FILES = (
    "lyricslarper.pyw",
    "install_shortcut.py",
    "Setup.bat",
    "requirements.txt",
    "README.md",
    "LICENSE",
)
_UPDATABLE_DIRS = ("src/lyricslarper",)


@dataclass(slots=True)
class UpdateInfo:
    """Result of checking GitHub Releases for a newer LyricsLarper version."""

    current_version: str
    latest_version: str
    has_update: bool
    release_url: str
    download_url: str = ""
    exe_download_url: str = ""
    release_notes: str = ""
    published_at: str = ""
    error: str = ""


def parse_version(raw: str) -> tuple[int, ...]:
    """Parse a semantic-like version string (e.g. 'v1.2.3' or '1.2.0-rc1') into an int tuple."""
    match = _VERSION_RE.search((raw or "").strip())
    if not match:
        return (0,)
    parts = [int(p) for p in match.group(1).split(".") if p.isdigit()]
    return tuple(parts) if parts else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if ``latest`` represents a strictly newer version than ``current``."""
    v_latest = parse_version(latest)
    v_current = parse_version(current)
    max_len = max(len(v_latest), len(v_current))
    p_latest = v_latest + (0,) * (max_len - len(v_latest))
    p_current = v_current + (0,) * (max_len - len(v_current))
    return p_latest > p_current


def _normalize_tag(tag: str) -> str:
    cleaned = (tag or "").strip()
    return cleaned[1:] if cleaned.lower().startswith("v") else cleaned


def parse_github_release_payload(
    payload: dict[str, Any],
    current_version: str = APP_VERSION,
    repo: str = GITHUB_REPO,
) -> UpdateInfo:
    """Parse a GitHub ``/releases/latest`` JSON payload into :class:`UpdateInfo`."""
    tag_name = str(payload.get("tag_name") or "").strip()
    latest_ver = _normalize_tag(tag_name) or current_version
    release_url = str(payload.get("html_url") or f"https://github.com/{repo}/releases").strip()
    notes = str(payload.get("body") or "").strip()
    published_at = str(payload.get("published_at") or "").strip()

    # Use GitHub's zipball_url (source archive) for source-based installs; only pick an attached
    # .zip asset if it's explicitly a source package (skip compiled Windows/exe binary bundles).
    download_url = str(payload.get("zipball_url") or "").strip()
    exe_download_url = ""
    assets = payload.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").lower()
            url = str(asset.get("browser_download_url") or "").strip()
            if name.endswith(".zip") and any(k in name for k in ("win", "x64", "exe")) and url and not exe_download_url:
                exe_download_url = url
            if name.endswith(".zip") and "source" in name and url:
                download_url = url
        if not download_url:
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                name = str(asset.get("name") or "").lower()
                url = str(asset.get("browser_download_url") or "").strip()
                if name.endswith(".zip") and not any(k in name for k in ("win", "exe", "x64", "setup")) and url:
                    download_url = url
                    break

    return UpdateInfo(
        current_version=current_version,
        latest_version=latest_ver,
        has_update=is_newer_version(latest_ver, current_version),
        release_url=release_url,
        download_url=download_url,
        exe_download_url=exe_download_url,
        release_notes=notes,
        published_at=published_at,
    )


def check_for_updates(
    current_version: str = APP_VERSION,
    repo: str = GITHUB_REPO,
    timeout_sec: float = 10.0,
) -> UpdateInfo:
    """Check GitHub Releases for a newer version of LyricsLarper."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    fallback_url = f"https://github.com/{repo}/releases"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": APP_USER_AGENT,
    }
    try:
        with httpx.Client(timeout=timeout_sec, follow_redirects=True, headers=headers) as client:
            resp = client.get(api_url)
            if resp.status_code == 404:
                return UpdateInfo(
                    current_version=current_version,
                    latest_version=current_version,
                    has_update=False,
                    release_url=fallback_url,
                )
            if resp.status_code == 403:
                return UpdateInfo(
                    current_version=current_version,
                    latest_version=current_version,
                    has_update=False,
                    release_url=fallback_url,
                    error="GitHub API rate limit reached — try again in a few minutes.",
                )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("Unexpected GitHub response format")
            return parse_github_release_payload(data, current_version=current_version, repo=repo)
    except httpx.HTTPError as exc:
        logger.warning("Update check network error: %s", exc)
        return UpdateInfo(
            current_version=current_version,
            latest_version=current_version,
            has_update=False,
            release_url=fallback_url,
            error="Could not reach GitHub (check internet connection).",
        )
    except Exception as exc:
        logger.warning("Update check failed: %s", exc)
        return UpdateInfo(
            current_version=current_version,
            latest_version=current_version,
            has_update=False,
            release_url=fallback_url,
            error=f"Update check failed: {exc}",
        )


def _find_archive_root(extract_dir: Path) -> Optional[Path]:
    """Locate the directory containing ``lyricslarper.pyw`` inside an extracted release ZIP."""
    if (extract_dir / "lyricslarper.pyw").is_file() and (extract_dir / "src" / "lyricslarper").is_dir():
        return extract_dir
    for child in extract_dir.iterdir():
        if child.is_dir() and (child / "lyricslarper.pyw").is_file() and (child / "src" / "lyricslarper").is_dir():
            return child
    return None


def _find_frozen_archive_root(extract_dir: Path, exe_name: str = "LyricsLarper.exe") -> Optional[Path]:
    """Locate the directory containing ``LyricsLarper.exe`` inside an extracted Windows build ZIP."""
    target = exe_name.lower()
    for p in extract_dir.iterdir():
        if p.is_file() and p.name.lower() == target:
            return extract_dir
    for child in extract_dir.iterdir():
        if not child.is_dir():
            continue
        for p in child.iterdir():
            if p.is_file() and p.name.lower() == target:
                return child
    return None


def _is_dir_writable(path: Path) -> bool:
    """Return True if the current user can create and delete files inside ``path``."""
    try:
        probe = path / f".lyricslarper_upd_probe_{os.getpid()}.tmp"
        probe.write_bytes(b"ok")
        probe.unlink()
        return True
    except OSError:
        return False


def build_frozen_updater_script(
    staged_dir: Path,
    install_dir: Path,
    exe_name: str,
    wait_pid: int,
    staging_root: Path,
) -> str:
    """Build a hidden Windows .cmd script that swaps a frozen PyInstaller --onedir build in-place.

    Mirrors ONLY ``_internal`` and copies top-level release files (never ``/MIR`` on ``install_dir``)
    so unrelated files in the same folder (e.g. Downloads/Desktop) can never be deleted.
    """
    staged_s = str(staged_dir.resolve())
    install_s = str(install_dir.resolve())
    staging_s = str(staging_root.resolve())
    exe_clean = Path(exe_name).name

    lines = [
        "@echo off",
        "setlocal",
        f'set "WAIT_PID={int(wait_pid)}"',
        "set /a TRIES=0",
        ":wait_loop",
        'tasklist /FI "PID eq %WAIT_PID%" 2>nul | find "%WAIT_PID%" >nul',
        "if not errorlevel 1 (",
        "    set /a TRIES+=1",
        "    if %TRIES% LSS 25 (",
        "        timeout /t 1 /nobreak >nul",
        "        goto wait_loop",
        "    )",
        ")",
        "timeout /t 1 /nobreak >nul",
        f'if exist "{staged_s}\\_internal" (',
        f'    robocopy "{staged_s}\\_internal" "{install_s}\\_internal" /E /MIR /R:8 /W:1 /NFL /NDL /NJH /NJS /NP >nul',
        ")",
        f'robocopy "{staged_s}" "{install_s}" "{exe_clean}" "README.md" "LICENSE" /R:8 /W:1 /NFL /NDL /NJH /NJS /NP >nul',
        f'start "" "{install_s}\\{exe_clean}"',
        f'rmdir /s /q "{staging_s}" >nul 2>&1',
        '(goto) 2>nul & del "%~f0"',
    ]
    return "\r\n".join(lines) + "\r\n"


def _download_frozen_and_spawn_updater(
    info: UpdateInfo,
    install_dir: Path,
    exe_name: str,
    emit: Callable[[float, str], None],
) -> tuple[bool, str]:
    """Download the standalone Windows ZIP, stage it in %TEMP%, and launch the detached swapper."""
    if not info.exe_download_url or sys.platform != "win32":
        return False, "frozen"
    if not _is_dir_writable(install_dir):
        logger.warning("Install dir %s is not writable; falling back to browser download", install_dir)
        return False, "frozen"

    staging_root = Path(tempfile.mkdtemp(prefix="lyricslarper_exe_upd_"))
    tmp_zip = staging_root / "release.zip"
    extract_dir = staging_root / "extracted"

    try:
        emit(0.05, f"Downloading v{info.latest_version}...")
        headers = {"User-Agent": APP_USER_AGENT}
        with httpx.Client(timeout=180.0, follow_redirects=True, headers=headers) as client:
            with client.stream("GET", info.exe_download_url) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                with open(tmp_zip, "wb") as out_f:
                    for chunk in resp.iter_bytes(chunk_size=131072):
                        if not chunk:
                            continue
                        out_f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            frac = 0.05 + 0.65 * min(1.0, downloaded / total)
                            dl_mb = downloaded / (1024 * 1024)
                            tot_mb = total / (1024 * 1024)
                            emit(frac, f"Downloading v{info.latest_version}... {dl_mb:.1f} / {tot_mb:.1f} MB")

        emit(0.76, "Extracting Windows update...")
        extract_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(tmp_zip, extract_dir)
        try:
            tmp_zip.unlink()
        except OSError:
            pass

        staged_dir = _find_frozen_archive_root(extract_dir, exe_name=exe_name)
        if staged_dir is None:
            raise ValueError(f"Update archive is missing {exe_name}")

        emit(0.92, "Preparing in-place update...")
        script_text = build_frozen_updater_script(
            staged_dir=staged_dir,
            install_dir=install_dir,
            exe_name=exe_name,
            wait_pid=os.getpid(),
            staging_root=staging_root,
        )
        fd, script_path_str = tempfile.mkstemp(prefix="lyricslarper_apply_", suffix=".cmd")
        os.close(fd)
        script_path = Path(script_path_str)
        script_path.write_text(script_text, encoding="utf-8")

        creation_flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        subprocess.Popen(
            ["cmd.exe", "/c", str(script_path)],
            cwd=str(Path(tempfile.gettempdir())),
            creationflags=creation_flags,
            close_fds=True,
        )
        emit(1.0, f"Installing v{info.latest_version} & restarting...")
        return True, "restarting_frozen"
    except httpx.HTTPError as exc:
        shutil.rmtree(staging_root, ignore_errors=True)
        logger.warning("Frozen update download failed: %s", exc)
        return False, "Download failed — check internet connection."
    except Exception as exc:
        shutil.rmtree(staging_root, ignore_errors=True)
        logger.exception("Frozen update staging failed")
        return False, f"Update failed: {exc}"


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Extract a ZIP archive safely, blocking path traversal outside ``dest_dir``."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (dest_resolved / member.filename).resolve()
            if dest_resolved != member_path and dest_resolved not in member_path.parents:
                raise ValueError(f"Unsafe path in update archive: {member.filename}")
        zf.extractall(dest_resolved)


def apply_update_from_zip(zip_path: Path, project_root: Path) -> bool:
    """Safely apply a downloaded LyricsLarper release ZIP into ``project_root``.

    Returns ``True`` if ``requirements.txt`` changed and needs ``pip install``.
    """
    old_req_path = project_root / "requirements.txt"
    old_req_bytes = old_req_path.read_bytes() if old_req_path.is_file() else b""

    with tempfile.TemporaryDirectory(prefix="lyricslarper_upd_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        _safe_extract_zip(zip_path, tmp_path)
        src_root = _find_archive_root(tmp_path)
        if src_root is None:
            raise ValueError("Downloaded archive is missing lyricslarper.pyw or src/lyricslarper/")

        # Copy updated package tree(s) cleanly
        for rel_dir in _UPDATABLE_DIRS:
            incoming_dir = src_root / rel_dir
            if not incoming_dir.is_dir():
                continue
            target_dir = project_root / rel_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            for item in incoming_dir.rglob("*"):
                if "__pycache__" in item.parts or item.suffix in (".pyc", ".pyo"):
                    continue
                rel_item = item.relative_to(incoming_dir)
                dest_item = target_dir / rel_item
                if item.is_dir():
                    dest_item.mkdir(parents=True, exist_ok=True)
                else:
                    dest_item.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dest_item)

        # Copy top-level scripts/docs
        for filename in _UPDATABLE_FILES:
            incoming_file = src_root / filename
            if incoming_file.is_file():
                shutil.copy2(incoming_file, project_root / filename)

    new_req_bytes = old_req_path.read_bytes() if old_req_path.is_file() else b""
    return new_req_bytes != old_req_bytes


def download_and_apply_update(
    info: UpdateInfo,
    project_root: Optional[Path] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> tuple[bool, str]:
    """Download a GitHub release ZIP and apply it automatically (both source and frozen EXE).

    Returns ``(ok, message)``:
    - Source install: returns ``(True, "Updated to vX.Y.Z! Restarting...")``
    - Frozen EXE install: stages the new build, spawns a silent swapper script, and returns
      ``(True, "restarting_frozen")`` so the app exits cleanly while the updater replaces files
      and relaunches ``LyricsLarper.exe``.
    - If a frozen install lacks write permissions or an EXE asset, returns ``(False, "frozen")``
      so the caller can fall back to opening the download URL.
    """

    def _emit(frac: float, msg: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(max(0.0, min(1.0, frac)), msg)
            except Exception:
                pass

    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return _download_frozen_and_spawn_updater(
            info=info,
            install_dir=exe_path.parent,
            exe_name=exe_path.name,
            emit=_emit,
        )

    if not info.download_url:
        return False, "Release has no downloadable ZIP archive."

    root = project_root if project_root is not None else get_project_root()

    fd, tmp_zip_str = tempfile.mkstemp(prefix="lyricslarper_release_", suffix=".zip")
    os.close(fd)
    tmp_zip = Path(tmp_zip_str)

    try:
        _emit(0.05, f"Downloading v{info.latest_version}...")
        headers = {"User-Agent": APP_USER_AGENT}
        with httpx.Client(timeout=60.0, follow_redirects=True, headers=headers) as client:
            with client.stream("GET", info.download_url) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                with open(tmp_zip, "wb") as out_f:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        out_f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            frac = 0.05 + 0.65 * min(1.0, downloaded / total)
                            _emit(frac, f"Downloading v{info.latest_version}... {int(downloaded / 1024)} KB")

        _emit(0.75, "Applying update files...")
        reqs_changed = apply_update_from_zip(tmp_zip, root)

        if reqs_changed:
            _emit(0.85, "Installing updated dependencies...")
            venv_py = root / ".venv" / "Scripts" / "python.exe"
            py_exe = str(venv_py) if venv_py.exists() else sys.executable
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                [py_exe, "-m", "pip", "install", "-r", str(root / "requirements.txt"), "--disable-pip-version-check"],
                capture_output=True,
                text=True,
                timeout=300,
                creationflags=creation_flags,
            )
            if res.returncode != 0:
                logger.warning("pip install during update failed: %s", res.stderr[-400:])
                return False, "Files updated, but pip install failed — run Setup.bat to finish."

        _emit(1.0, f"Updated to v{info.latest_version}!")
        return True, f"Updated to v{info.latest_version}! Restarting..."
    except httpx.HTTPError as exc:
        logger.warning("Update download failed: %s", exc)
        return False, "Download failed — check internet connection."
    except Exception as exc:
        logger.exception("Update installation failed")
        return False, f"Update failed: {exc}"
    finally:
        try:
            if tmp_zip.exists():
                tmp_zip.unlink()
        except OSError:
            pass


__all__ = [
    "GITHUB_REPO",
    "GITHUB_URL",
    "UpdateInfo",
    "apply_update_from_zip",
    "build_frozen_updater_script",
    "check_for_updates",
    "download_and_apply_update",
    "is_newer_version",
    "parse_github_release_payload",
    "parse_version",
]
