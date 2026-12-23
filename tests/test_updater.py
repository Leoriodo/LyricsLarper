"""Unit tests for the GitHub Releases update checker and safe ZIP updater."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.updater import (
    _find_frozen_archive_root,
    apply_update_from_zip,
    build_frozen_updater_script,
    is_newer_version,
    parse_github_release_payload,
    parse_version,
)


class TestVersionComparison:
    def test_parse_version_variants(self) -> None:
        assert parse_version("v1.0.0") == (1, 0, 0)
        assert parse_version("V2.3.10") == (2, 3, 10)
        assert parse_version("1.4.2-beta.1") == (1, 4, 2)
        assert parse_version("invalid") == (0,)

    def test_is_newer_version(self) -> None:
        assert is_newer_version("v1.0.1", "1.0.0") is True
        assert is_newer_version("1.1", "1.0.9") is True
        assert is_newer_version("2.0.0", "1.9.9") is True
        assert is_newer_version("v1.0.0", "1.0.0") is False
        assert is_newer_version("0.9.9", "1.0.0") is False


class TestGitHubPayloadParsing:
    def test_prefers_zipball_over_windows_exe_binary_asset(self) -> None:
        payload = {
            "tag_name": "v1.2.0",
            "html_url": "https://github.com/Leoriodo/LyricsLarper/releases/tag/v1.2.0",
            "body": "Added awesome new feature",
            "published_at": "2026-12-20T12:00:00Z",
            "zipball_url": "https://api.github.com/repos/Leoriodo/LyricsLarper/zipball/v1.2.0",
            "assets": [
                {
                    "name": "LyricsLarper-Windows-x64.zip",
                    "browser_download_url": "https://github.com/Leoriodo/LyricsLarper/releases/download/v1.2.0/LyricsLarper-Windows-x64.zip",
                }
            ],
        }
        info = parse_github_release_payload(payload, current_version="1.0.0")
        assert info.has_update is True
        assert info.latest_version == "1.2.0"
        assert info.download_url == payload["zipball_url"]
        assert "awesome" in info.release_notes

    def test_prefers_explicit_source_zip_asset_when_present(self) -> None:
        payload = {
            "tag_name": "v1.2.0",
            "html_url": "https://github.com/Leoriodo/LyricsLarper/releases/tag/v1.2.0",
            "zipball_url": "https://api.github.com/repos/Leoriodo/LyricsLarper/zipball/v1.2.0",
            "assets": [
                {
                    "name": "LyricsLarper-Windows-x64.zip",
                    "browser_download_url": "https://example.com/LyricsLarper-Windows-x64.zip",
                },
                {
                    "name": "LyricsLarper-source-v1.2.0.zip",
                    "browser_download_url": "https://example.com/LyricsLarper-source-v1.2.0.zip",
                },
            ],
        }
        info = parse_github_release_payload(payload, current_version="1.0.0")
        assert info.download_url.endswith("LyricsLarper-source-v1.2.0.zip")

    def test_falls_back_to_zipball_and_detects_up_to_date(self) -> None:
        payload = {
            "tag_name": "v1.0.0",
            "html_url": "https://github.com/Leoriodo/LyricsLarper/releases/tag/v1.0.0",
            "zipball_url": "https://api.github.com/repos/Leoriodo/LyricsLarper/zipball/v1.0.0",
            "assets": [],
        }
        info = parse_github_release_payload(payload, current_version="1.0.0")
        assert info.has_update is False
        assert info.latest_version == "1.0.0"
        assert info.download_url == payload["zipball_url"]


class TestApplyUpdateFromZip:
    def test_updates_app_files_and_preserves_venv_and_detects_requirements_change(
        self, tmp_path: Path
    ) -> None:
        project = tmp_path / "app"
        (project / ".venv").mkdir(parents=True)
        (project / ".venv" / "keep.txt").write_text("untouched", encoding="utf-8")
        (project / "src" / "lyricslarper").mkdir(parents=True)
        (project / "src" / "lyricslarper" / "__init__.py").write_text(
            'APP_VERSION = "1.0.0"\n', encoding="utf-8"
        )
        (project / "lyricslarper.pyw").write_text("# old\n", encoding="utf-8")
        (project / "requirements.txt").write_text("PySide6>=6.7.0\n", encoding="utf-8")

        # Simulate GitHub zipball structure with single top-level folder
        zip_path = tmp_path / "release.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("Leoriodo-LyricsLarper-abc123/lyricslarper.pyw", "# new launcher\n")
            zf.writestr(
                "Leoriodo-LyricsLarper-abc123/src/lyricslarper/__init__.py",
                'APP_VERSION = "1.1.0"\n',
            )
            zf.writestr(
                "Leoriodo-LyricsLarper-abc123/requirements.txt",
                "PySide6>=6.7.0\nhttpx>=0.27.0\n",
            )

        reqs_changed = apply_update_from_zip(zip_path, project)
        assert reqs_changed is True
        assert (project / "lyricslarper.pyw").read_text(encoding="utf-8") == "# new launcher\n"
        assert '1.1.0' in (project / "src" / "lyricslarper" / "__init__.py").read_text(encoding="utf-8")
        # .venv must remain completely untouched
        assert (project / ".venv" / "keep.txt").read_text(encoding="utf-8") == "untouched"

    def test_rejects_zip_slip_traversal(self, tmp_path: Path) -> None:
        project = tmp_path / "app"
        project.mkdir()
        zip_path = tmp_path / "evil.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("../escaped.txt", "pwned")

        with pytest.raises(ValueError, match="Unsafe path"):
            apply_update_from_zip(zip_path, project)


class TestFrozenExeSelfUpdater:
    def test_find_frozen_archive_root_nested_and_flat(self, tmp_path: Path) -> None:
        nested = tmp_path / "ext1" / "LyricsLarper"
        nested.mkdir(parents=True)
        (nested / "LyricsLarper.exe").write_bytes(b"MZ")
        assert _find_frozen_archive_root(tmp_path / "ext1") == nested

        flat = tmp_path / "ext2"
        flat.mkdir()
        (flat / "LyricsLarper.exe").write_bytes(b"MZ")
        assert _find_frozen_archive_root(flat) == flat

    def test_updater_script_mirrors_only_internal_and_preserves_parent_files(
        self, tmp_path: Path
    ) -> None:
        staged = tmp_path / "staging" / "extracted" / "LyricsLarper"
        install = tmp_path / "install"
        (staged / "_internal").mkdir(parents=True)
        install.mkdir()

        script = build_frozen_updater_script(
            staged_dir=staged,
            install_dir=install,
            exe_name="LyricsLarper.exe",
            wait_pid=424242,
            staging_root=tmp_path / "staging",
        )
        assert 'WAIT_PID=424242' in script
        # Must mirror _internal cleanly...
        assert f'robocopy "{staged.resolve()}\\_internal" "{install.resolve()}\\_internal" /E /MIR' in script
        # ...and copy top-level files WITHOUT /MIR on install_dir itself
        top_copy = f'robocopy "{staged.resolve()}" "{install.resolve()}" "LyricsLarper.exe" "README.md" "LICENSE"'
        assert top_copy in script
        assert f'"{install.resolve()}" /E /MIR' not in script
        assert f'start "" "{install.resolve()}\\LyricsLarper.exe"' in script
