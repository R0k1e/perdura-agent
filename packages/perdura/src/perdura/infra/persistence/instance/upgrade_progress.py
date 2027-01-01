"""What a start says while it converts an Instance.

`perdura update` and the desktop's start page show the lines that carry the mark.
"""

from __future__ import annotations

from loguru import logger

UPGRADE_PROGRESS_MARK = "[upgrade progress] "


def tell_upgrade_progress(doing: str, position: int, total: int) -> None:
    """Say which store is next, at most once for each twentieth of them."""

    if position == 0 or position * 20 // total > (position - 1) * 20 // total:
        logger.info(
            "{}{}: store {} of {}", UPGRADE_PROGRESS_MARK, doing, position + 1, total
        )


__all__ = ["UPGRADE_PROGRESS_MARK", "tell_upgrade_progress"]
