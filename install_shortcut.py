#!/usr/bin/env python
"""Create Windows Start Menu / Desktop shortcuts and optionally enable login auto-start."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from lyricslarper.shortcuts import install_shortcuts, set_startup_enabled


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install LyricsLarper Windows shortcuts.")
    parser.add_argument("--no-desktop", action="store_true", help="Skip Desktop shortcut.")
    parser.add_argument("--no-start-menu", action="store_true", help="Skip Start Menu shortcut.")
    parser.add_argument(
        "--startup",
        action="store_true",
        help="Also enable launching LyricsLarper silently at Windows login.",
    )
    args = parser.parse_args(argv)

    created = install_shortcuts(
        start_menu=not args.no_start_menu,
        desktop=not args.no_desktop,
    )
    for path in created:
        print(f"Created shortcut: {path}")

    if args.startup:
        if set_startup_enabled(True):
            print("Enabled Windows login auto-start.")
        else:
            print("Warning: could not register Windows login auto-start.")

    return 0 if created else 1


if __name__ == "__main__":
    raise SystemExit(main())
