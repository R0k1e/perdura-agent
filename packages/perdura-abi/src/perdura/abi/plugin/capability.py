"""Canonical execution authority and plugin capability contracts."""

from __future__ import annotations

from enum import StrEnum


class AccessScope(StrEnum):
    FILE = "FILE"
    PROCESS = "PROCESS"


__all__ = [
    "AccessScope",
]
