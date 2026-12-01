"""Durable Task inbox delivery phases shared across Perdura boundaries."""

from __future__ import annotations

from enum import StrEnum, unique


@unique
class RunInboxDeliveryPhase(StrEnum):
    """How far one Message has travelled into its owner Task's inbox.

    One vocabulary for every surface that names a delivery: the Job reducer that
    advances it, the channel view an Agent reads back, and the public Event
    activity view that reports whether a msg action reached its owner.
    """

    PENDING = "pending"
    RESERVED = "reserved"
    CONSUMED = "consumed"


__all__ = ["RunInboxDeliveryPhase"]
