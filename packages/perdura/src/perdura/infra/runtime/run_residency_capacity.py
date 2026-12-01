"""Host-wide capacity for native Run residencies."""

from __future__ import annotations

from collections.abc import Callable

import anyio
from perdura.primitive.identities import ContextId, RunId

ResidencyKey = tuple[ContextId, RunId]
CapacityListener = Callable[[], None]


class RunResidencyCapacity:
    """Bound all Python Run residencies managed by one execution supervisor."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("Run residency capacity must be positive")
        self._limit = limit
        self._residents: set[ResidencyKey] = set()
        self._lock = anyio.Lock()
        self._listeners: set[CapacityListener] = set()

    def subscribe(self, listener: CapacityListener) -> Callable[[], None]:
        self._listeners.add(listener)

        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()

    async def reserve(self, key: ResidencyKey) -> bool:
        """Reserve a residency, or keep one already held; refuse at the limit."""
        async with self._lock:
            if key in self._residents:
                return True
            if len(self._residents) < self._limit:
                self._residents.add(key)
                return True
            return False

    async def release(self, key: ResidencyKey) -> None:
        async with self._lock:
            removed = key in self._residents
            self._residents.discard(key)
        if removed:
            self._notify()
