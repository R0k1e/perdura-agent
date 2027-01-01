"""Which threads of the Host have a Context's store open for a read.

A read-only connection writes beside the store: it makes the index of the log
again when the last writer took it away. So a store is copied or removed only
after its last read has ended.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Condition

from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.primitive.identities import ContextId


class StoreReads:
    def __init__(self) -> None:
        self._changed = Condition()
        self._running: Counter[ContextId] = Counter()
        self._ended: set[ContextId] = set()

    @contextmanager
    def admitted(self, context_id: ContextId) -> Iterator[None]:
        """Hold the store open for one read; refused once its reads have ended."""

        with self._changed:
            if context_id in self._ended:
                raise ContextRuntimeUnavailableError(context_id)
            self._running[context_id] += 1
        try:
            yield
        finally:
            with self._changed:
                self._running[context_id] -= 1
                if not self._running[context_id]:
                    del self._running[context_id]
                    self._changed.notify_all()

    def end(self, context_id: ContextId, *, within_seconds: float) -> None:
        """Admit no further read of the store and wait for those that run."""

        with self._changed:
            self._ended.add(context_id)
            if not self._changed.wait_for(
                lambda: context_id not in self._running, within_seconds
            ):
                raise TimeoutError(
                    f"A read of this Context has not ended: {context_id}"
                )


__all__ = ["StoreReads"]
