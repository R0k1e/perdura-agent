"""Whether a human is expected to answer a Job's requests."""

from __future__ import annotations

from enum import StrEnum


class RunInteractionMode(StrEnum):
    """Whether a one-shot Run may wait for a human interaction."""

    INTERACTIVE = "interactive"
    NON_INTERACTIVE = "non_interactive"


__all__ = ["RunInteractionMode"]
