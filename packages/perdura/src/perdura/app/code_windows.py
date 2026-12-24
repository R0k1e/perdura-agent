"""Which code no longer answers the inference that submitted it, on this Host.

An inference that calls the code tool waits for its code until it closes the
window of that turn. The settlement of the code asks, under the same lock,
whether the window was closed: until then the settlement is claimed inline and
answers the call; afterwards the CodeRun ran on in the background and its
settlement wakes the Agent.

Nothing here is recorded, and a window needs no opening. An inference that a
Host left open is replayed from its first turn by the next start, so code that
settles before the replay reaches its turn answers it there. An inference that
ended awaits nothing: the settlement decides that where it commits.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import anyio
from perdura.primitive.identities import ContextId, OperationId


@dataclass
class _ContextWindows:
    lock: anyio.Lock = field(default_factory=anyio.Lock)
    # (inference, turn) of every window the inference running now closed.
    closed: set[tuple[OperationId, int]] = field(default_factory=set)


class CodeWindows:
    """The code windows closed on this Host, one lock per Context."""

    def __init__(self) -> None:
        self._contexts: dict[ContextId, _ContextWindows] = {}

    async def close(
        self, context_id: ContextId, inference_id: OperationId, turn: int
    ) -> None:
        """Close one window; a settlement deciding meanwhile finishes first.

        Once this returns, the settlement of the turn's code either committed
        as claimed inline, or it commits later as a background settlement.
        """

        entry = self._contexts.setdefault(context_id, _ContextWindows())
        async with entry.lock:
            entry.closed.add((inference_id, turn))

    def inference_stopped(self, context_id: ContextId) -> None:
        """Forget the closed windows: a later run of the inference replays them."""

        entry = self._contexts.get(context_id)
        if entry is None:
            return
        entry.closed.clear()
        if not entry.lock.locked():
            del self._contexts[context_id]

    @asynccontextmanager
    async def settling(
        self, context_id: ContextId, inference_id: OperationId | None, turn: int | None
    ) -> AsyncIterator[bool]:
        """Whether this code still answers its call, held until its settlement commits."""

        if inference_id is None or turn is None:
            yield False
            return
        entry = self._contexts.setdefault(context_id, _ContextWindows())
        async with entry.lock:
            yield (inference_id, turn) not in entry.closed


__all__ = ["CodeWindows"]
