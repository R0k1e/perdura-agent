# /// script
# requires-python = ">=3.13"
# dependencies = ["dmgbuild==1.6.7"]
# ///
"""Build the Finder drag-to-install layout without a window server."""

from __future__ import annotations

import argparse
from pathlib import Path

import dmgbuild


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("image", type=Path)
    args = parser.parse_args()
    app = args.app.resolve()
    dmgbuild.build_dmg(
        filename=str(args.image.resolve()),
        volume_name="Perdura",
        settings={
            "format": "UDZO",
            "files": [str(app)],
            "symlinks": {"Applications": "/Applications"},
            "background": "builtin-arrow",
            "window_rect": ((100, 100), (640, 280)),
            "icon_size": 96,
            "icon_locations": {app.name: (140, 120), "Applications": (500, 120)},
            "hide_extensions": [app.name],
        },
    )


if __name__ == "__main__":
    main()
