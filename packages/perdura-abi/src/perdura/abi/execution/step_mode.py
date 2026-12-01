"""Durable execution mode values shared across Perdura boundaries."""

from __future__ import annotations

from enum import StrEnum, unique


@unique
class StepMode(StrEnum):
    """Kernel-selected execution policy of one durable Step."""

    NORMAL = "normal"
    MAINTENANCE = "maintenance"
    COMPRESSION = "compression"


__all__ = ["StepMode"]
