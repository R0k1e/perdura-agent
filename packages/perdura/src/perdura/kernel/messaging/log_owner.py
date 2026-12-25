"""Who one MessageLog belongs to: the Instance or one Context."""

from __future__ import annotations

from typing import NewType

LogOwnerId = NewType("LogOwnerId", str)


__all__ = [
    "LogOwnerId",
]
