"""Planes `context.search` matches a query against."""

from __future__ import annotations

from enum import StrEnum


class SearchPlane(StrEnum):
    """One plane `context.search` matches its query against."""

    CODE = "code"
    MAILBOX = "mailbox"
    OBSERVATION = "observation"


# An observation excerpt spans this many characters on each side of a match,
# so one excerpt is at most 2 * radius + len(query) characters.
OBSERVATION_EXCERPT_RADIUS = 300

# At most this many excerpts per Step.
OBSERVATION_MAX_EXCERPTS_PER_STEP = 3


__all__ = [
    "OBSERVATION_EXCERPT_RADIUS",
    "OBSERVATION_MAX_EXCERPTS_PER_STEP",
    "SearchPlane",
]
