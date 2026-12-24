"""Which inferences wait inside a code window, as this Host runs them.

An inference that calls the code tool opens a window for the turn before its
code is submitted and closes it when it stops waiting. The settlement of that
code asks, under the same lock, whether the window is still open: if it is,
the settlement is claimed inline and answers the call; if it is not, the
CodeRun ran on in the background and its settlement wakes the Agent.

Nothing here is recorded. A window lives as long as the inference that waits
in it, so a Host that stops closes every window. Code it interrupted answers
the inference that submitted it while that one is open, since the next start
replays it, and reaches the next inference as a background settlement otherwise.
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
    # (inference, turn) of every window open now.
    open: set[tuple[OperationId, int]] = field(default_factory=set)
    settling: int = 0


class CodeWindows:
    """The code windows open on this Host, one lock per Context."""

    def __init__(self) -> None:
        self._contexts: dict[ContextId, _ContextWindows] = {}

    def open(self, context_id: ContextId, inference_id: OperationId, turn: int) -> None:
        """Open the window of one turn, before its code can be submitted."""

        entry = self._contexts.setdefault(context_id, _ContextWindows())
        entry.open.add((inference_id, turn))

    async def close(
        self, context_id: ContextId, inference_id: OperationId, turn: int
    ) -> None:
        """Close one window; a settlement deciding meanwhile finishes first.

        Once this returns, the settlement of the turn's code either committed
        as claimed inline, or it commits later as a background settlement.
        """

        entry = self._contexts.get(context_id)
        if entry is None:
            return
        with anyio.CancelScope(shield=True):
            async with entry.lock:
                entry.open.discard((inference_id, turn))
        self._prune(context_id, entry)

    @asynccontextmanager
    async def settling(
        self, context_id: ContextId, inference_id: OperationId | None, turn: int | None
    ) -> AsyncIterator[bool]:
        """Whether the window of this code is open, held until its settlement commits."""

        entry = self._contexts.get(context_id)
        if entry is None or inference_id is None or turn is None:
            yield False
            return
        entry.settling += 1
        try:
            async with entry.lock:
                yield (inference_id, turn) in entry.open
        finally:
            entry.settling -= 1
            self._prune(context_id, entry)

    def _prune(self, context_id: ContextId, entry: _ContextWindows) -> None:
        if (
            not entry.open
            and not entry.settling
            and self._contexts.get(context_id) is entry
        ):
            del self._contexts[context_id]


__all__ = ["CodeWindows"]
