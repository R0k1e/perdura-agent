"""Cross-boundary onboarding phase shared by Instance and Dashboard."""

from enum import StrEnum


class SetupPhase(StrEnum):
    NOT_STARTED = "not_started"
    INCOMPLETE = "incomplete"
    COMPLETE = "complete"


__all__ = ["SetupPhase"]
