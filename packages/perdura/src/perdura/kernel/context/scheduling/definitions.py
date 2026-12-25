"""Internal Schedule definitions owned by the Job registry."""

from __future__ import annotations

from perdura.primitive.identities import (
    CommandName,
)

CANCEL_SCHEDULE = CommandName("schedule.cancel")


__all__ = [
    "CANCEL_SCHEDULE",
]
