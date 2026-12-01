"""One derived index per live value, held beside the value rather than in it.

A frozen state value is immutable, so any lookup structure derived from it is
fixed for the value's whole life and can be built once instead of on every
question. Keeping that structure outside the model keeps it out of what the
value is worth comparing, dumping or persisting -- a pydantic private attribute
would enter `__eq__` and the model's own private state -- and keying it by the
live instance means a `model_copy` or a new state version never reads another
instance's index. The entry dies with the value it describes, so nothing here
pins state that is no longer reachable.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable


class DerivedIndex[Owner, Value]:
    """The index of one kind, one per live owner instance."""

    __slots__ = ("_entries",)

    def __init__(self) -> None:
        self._entries: dict[int, tuple[weakref.ref[Owner], Value]] = {}

    def of(self, owner: Owner, build: Callable[[], Value]) -> Value:
        """This owner's index, built on the first question asked of it."""

        held = self.held(owner)
        if held is not None:
            return held
        return self.remember(owner, build())

    def held(self, owner: Owner) -> Value | None:
        """This owner's index if one was built or carried to it, else None."""

        entry = self._entries.get(id(owner))
        if entry is not None and entry[0]() is owner:
            return entry[1]
        return None

    def remember(self, owner: Owner, value: Value) -> Value:
        """Hold `value` as `owner`'s index, e.g. one carried from a predecessor."""

        key = id(owner)
        entries = self._entries

        def _forget(_reference: weakref.ref[Owner]) -> None:
            held = entries.get(key)
            if held is not None and held[0]() is None:
                del entries[key]

        entries[key] = (weakref.ref(owner, _forget), value)
        return value


__all__ = ["DerivedIndex"]
