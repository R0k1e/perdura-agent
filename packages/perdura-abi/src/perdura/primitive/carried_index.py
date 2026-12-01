"""Holding an index a change carried, checked against a rebuilt one on request.

A derived index (`DerivedIndex`) is built once per state value. A value a
command derives from an installed one can instead be handed the installed
value's index moved over what the command changed, so no reader rebuilds it
from the whole history. That carried index is sound only if it equals the one
the value itself would build; with the incremental cross-check on
(`cross_check_incremental_state`), every carried index is compared with that
rebuilt one before it is held.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identity_span import (
    IncrementalStateDiverged,
    cross_check_incremental_state,
)


def remember_carried[Owner, Value](
    indexes: DerivedIndex[Owner, Value],
    owner: Owner,
    carried: Value,
    *,
    rebuilt: Callable[[], Value],
    name: str,
) -> Value:
    """Hold `carried` as `owner`'s index, refusing one that differs when checked."""

    if cross_check_incremental_state() and carried != rebuilt():
        raise IncrementalStateDiverged(
            f"{name}: a carried index differs from the one its value builds"
        )
    return indexes.remember(owner, carried)


__all__ = ["remember_carried"]
