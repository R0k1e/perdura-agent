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
    # Reserve allocation space for all bundle files, and headroom for APFS
    # metadata and Finder assets. dmgbuild shrinks the image before compression.
    block_size = 4096
    file_bytes = sum(
        ((entry.lstat().st_size + block_size - 1) // block_size) * block_size
        for entry in app.rglob("*")
    )
    staging_bytes = file_bytes + max(file_bytes // 4, 256 * 1024 * 1024)
    dmgbuild.build_dmg(
        filename=str(args.image.resolve()),
        volume_name="Perdura",
        settings={
            "format": "UDZO",
            "filesystem": "APFS",
            "size": f"{(staging_bytes + 1023) // 1024}k",
            "files": [str(app)],
            "symlinks": {"Applications": "/Applications"},
            "background": "builtin-arrow",
            "window_rect": ((100, 100), (640, 280)),
            "icon_size": 96,
            "icon_locations": {app.name: (140, 120), "Applications": (500, 120)},
        },
    )


if __name__ == "__main__":
    main()
