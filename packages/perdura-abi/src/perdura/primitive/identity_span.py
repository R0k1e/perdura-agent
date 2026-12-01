"""Where two immutable sequences stop holding the same objects.

A command derives its resulting state from the installed one, so an unchanged
member of a tuple is the same object in both. `identity_span` names the one
span outside which both tuples hold the same objects at the same positions:
everything a consumer must look at to learn what changed, and nothing else.
The comparison is by identity alone, one pointer comparison per retained
member inside the interpreter's own iteration, and it never calls `__eq__`,
hashes, or touches a member's fields.

Layer constraint: only imports from stdlib.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import compress, count
from operator import is_not

CROSS_CHECK_INCREMENTAL_STATE_ENV = "PERDURA_CROSS_CHECK_INCREMENTAL_STATE"


def cross_check_incremental_state() -> bool:
    """Whether every incremental state decision is compared with its full oracle.

    The incremental validator and commit planner are sound only if identity
    never hides a change. With this set, each of them also computes the answer
    the whole-collection path gives and refuses to proceed when the two
    differ, so a test run proves the equivalence on every commit it makes.
    """

    return os.environ.get(CROSS_CHECK_INCREMENTAL_STATE_ENV, "") == "1"


class IncrementalStateDiverged(RuntimeError):
    """An incremental state decision differed from the full oracle's."""


@dataclass(frozen=True, slots=True)
class IdentitySpan:
    """The changed span of one sequence pair.

    `previous[start:previous_stop]` is what left and
    `resulting[start:resulting_stop]` is what arrived; every member before
    `start` and every member after the two stops is the same object at the
    same position in both.
    """

    start: int
    previous_stop: int
    resulting_stop: int

    @property
    def appends_only(self) -> bool:
        return self.previous_stop == self.start


def identical_prefix_length(
    previous: Sequence[object],
    resulting: Sequence[object],
) -> int:
    """How many leading members are the same objects in both sequences."""

    return next(
        compress(count(), map(is_not, previous, resulting)),
        min(len(previous), len(resulting)),
    )


def identical_suffix_length(
    previous: Sequence[object],
    resulting: Sequence[object],
) -> int:
    """How many trailing members are the same objects in both sequences."""

    return next(
        compress(count(), map(is_not, reversed(previous), reversed(resulting))),
        min(len(previous), len(resulting)),
    )


def identity_span(
    previous: Sequence[object],
    resulting: Sequence[object],
) -> IdentitySpan | None:
    """The one span where the sequences differ, or None when they do not.

    A trailing run of the same objects is retained only when both sequences
    have the same length, because only then does it keep its positions too.
    """

    if previous is resulting:
        return None
    start = identical_prefix_length(previous, resulting)
    previous_length = len(previous)
    resulting_length = len(resulting)
    if start == previous_length == resulting_length:
        return None
    suffix = 0
    if previous_length == resulting_length:
        suffix = min(
            identical_suffix_length(previous, resulting),
            previous_length - start,
        )
    return IdentitySpan(
        start=start,
        previous_stop=previous_length - suffix,
        resulting_stop=resulting_length - suffix,
    )


def carried_positions[KeyT](
    previous: Mapping[KeyT, int],
    leaving: Mapping[KeyT, int],
    arriving: Mapping[KeyT, int],
) -> Mapping[KeyT, int]:
    """The key-to-position map of a sequence after one span changed.

    `previous` maps every key of the previous sequence to its position,
    `leaving` the keys of the members that left the span and `arriving` those
    that arrived in it. Outside the span nothing moved, so a change that keeps
    every key where it was keeps `previous` itself; any other change copies it
    once and applies the span.
    """

    if len(leaving) == len(arriving) and all(
        leaving.get(key) == position for key, position in arriving.items()
    ):
        return previous
    resulting = dict(previous)
    for key in leaving:
        del resulting[key]
    resulting.update(arriving)
    return resulting


__all__ = [
    "CROSS_CHECK_INCREMENTAL_STATE_ENV",
    "IdentitySpan",
    "IncrementalStateDiverged",
    "carried_positions",
    "cross_check_incremental_state",
    "identical_prefix_length",
    "identical_suffix_length",
    "identity_span",
]
