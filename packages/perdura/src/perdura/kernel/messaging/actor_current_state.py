"""Immutable contracts for atomically materialized Actor current state."""

from __future__ import annotations

from typing import NewType

ActorStateOwnerId = NewType("ActorStateOwnerId", str)


__all__ = [
    "ActorStateOwnerId",
]
