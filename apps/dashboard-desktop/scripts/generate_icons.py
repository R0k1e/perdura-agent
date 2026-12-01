"""Regenerate the desktop raster icon set from the vector source.

Renders ``src-tauri/icons/source/icon-macos.svg`` to a transparent 1024 px PNG
with headless Chromium, then lets the Tauri CLI derive every file the bundle
ships in ``src-tauri/icons/`` (PNG sizes, Windows tiles, ``icon.icns`` and
``icon.ico``). Run from the repository root:

    mise exec -- uv run --no-sync python apps/dashboard-desktop/scripts/generate_icons.py
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

ICONS = Path(__file__).resolve().parents[1] / "src-tauri" / "icons"
SOURCE = ICONS / "source" / "icon-macos.svg"
SIZE = 1024


def render(svg: Path, png: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": SIZE, "height": SIZE})
        page.goto(svg.as_uri())
        page.screenshot(path=str(png), omit_background=True)
        browser.close()


def main() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        master = work / "icon.png"
        render(SOURCE, master)
        out = work / "out"
        subprocess.run(
            [
                "npm",
                "exec",
                "--workspace",
                "perdura-dashboard-desktop",
                "--",
                "tauri",
                "icon",
                str(master),
                "--output",
                str(out),
            ],
            check=True,
        )
        for existing in sorted(ICONS.iterdir()):
            if existing.is_file():
                shutil.copyfile(out / existing.name, existing)


if __name__ == "__main__":
    main()
