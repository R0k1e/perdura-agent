"""Bounded in-memory cache of settled Home and period figures for closed children."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from anyio.lowlevel import checkpoint
from perdura.app.context_receipt_period import ClosedReceiptTotals
from perdura.kernel.actor.log_advance import ContextChangeSubscription
from perdura.primitive.identities import ContextId, OccurredAt

# Maximum closed child Contexts kept in memory; entries are O(models) regardless
# of turn count and evicted least-recently-used.
CLOSED_CHILD_FIGURES_LIMIT = 16_384


@dataclass(frozen=True, slots=True)
class ClosedChildFigures:
    """Immutable Home and period bounds of one closed child Context."""

    updated_at: OccurredAt | None
    totals: ClosedReceiptTotals


@dataclass(eq=False, slots=True)
class _InFlightRead:
    context_id: ContextId
    tainted: bool = False


class ClosedChildFiguresCache:
    """Bounded LRU cache of closed-child figures invalidated by log advances.

    Owns one ContextChangeSubscription and marks reads under way on every drain
    so a concurrent request can never hide a reopen, commit, deletion, or
    unscoped advance from a read in flight.
    """

    def __init__(
        self,
        changes: ContextChangeSubscription,
        *,
        limit: int = CLOSED_CHILD_FIGURES_LIMIT,
    ) -> None:
        if limit < 1:
            raise ValueError("ClosedChildFiguresCache limit must be positive")
        self._changes = changes
        self._limit = limit
        self._entries: OrderedDict[ContextId, ClosedChildFigures] = OrderedDict()
        self._in_flight: set[_InFlightRead] = set()

    async def aclose(self) -> None:
        await self._changes.aclose()

    def prune(self, live_ids: frozenset[ContextId]) -> None:
        """Apply queued changes and drop Contexts absent from the live directory."""
        self._drain()
        for read in self._in_flight:
            if read.context_id not in live_ids:
                read.tainted = True
        if not self._entries:
            return
        for context_id in tuple(self._entries):
            if context_id not in live_ids:
                del self._entries[context_id]

    async def get_or_read[AnswerT](
        self,
        context_id: ContextId,
        *,
        accept: Callable[[ClosedChildFigures], bool],
        read: Callable[[], Awaitable[tuple[AnswerT, ClosedChildFigures | None]]],
    ) -> ClosedChildFigures | AnswerT:
        """Return kept figures when accepted, else read and keep if still current."""
        self._drain()
        cached = self._entries.get(context_id)
        if cached is not None:
            self._entries.move_to_end(context_id)
            if accept(cached):
                return cached
        token = _InFlightRead(context_id)
        self._in_flight.add(token)
        try:
            await checkpoint()
            answer, figures = await read()
        finally:
            self._drain()
            self._in_flight.discard(token)
        if figures is not None and not token.tainted:
            self._entries[context_id] = figures
            self._entries.move_to_end(context_id)
            while len(self._entries) > self._limit:
                self._entries.popitem(last=False)
        return answer

    def _drain(self) -> None:
        changes = self._changes.take_nowait()
        if changes.unscoped:
            self._entries.clear()
            for read in self._in_flight:
                read.tainted = True
            return
        if not changes.contexts:
            return
        for context_id in changes.contexts:
            self._entries.pop(context_id, None)
        for read in self._in_flight:
            if read.context_id in changes.contexts:
                read.tainted = True


__all__ = [
    "CLOSED_CHILD_FIGURES_LIMIT",
    "ClosedChildFigures",
    "ClosedChildFiguresCache",
]
