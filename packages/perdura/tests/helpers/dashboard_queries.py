"""Dashboard queries over a test's own read port."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_activity_queries import (
    ContextActivityQueries,
    ContextActivityReadPort,
)
from perdura.app.context_dashboard_queries import (
    ContextDashboardQueries,
    ContextDashboardReadPort,
)
from perdura.app.context_result_queries import ContextResultQueries
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, MessageId, OccurredAt

from helpers.history_rows import HeldRows


class StateRows:
    """Reads of a port that states its Contexts as values.

    A subclass gives `snapshot`; each question is asked of the rows that hold
    what the snapshot says.
    """

    _held: tuple[ContextState, HeldRows] | None = None

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        raise NotImplementedError

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        state = await self.snapshot(call, context_id)
        if self._held is None or self._held[0] is not state:
            self._held = state, HeldRows.of(state)
        return self._held[1].ask(question)

    async def receipt_positions(
        self, *_args: object
    ) -> tuple[int, dict[MessageId, int]]:
        return 0, {}

    async def work_ends(self, *_args: object) -> tuple[()]:
        return ()


class _NoActivity:
    """An activity log that holds nothing."""

    async def message(self, *_args: object) -> None:
        return None

    async def named_time_page(self, *_args: object, **_options: object) -> tuple[()]:
        return ()


def dashboard_queries(
    port: object, *, clock: Callable[[], OccurredAt], **options: object
) -> ContextDashboardQueries:
    """Build the queries with an empty activity log unless the test gives one."""

    options.setdefault("result_queries", ContextResultQueries(port, clock=clock))
    options.setdefault(
        "activity_queries",
        ContextActivityQueries(cast("ContextActivityReadPort", _NoActivity())),
    )
    return ContextDashboardQueries(
        cast("ContextDashboardReadPort", port), clock=clock, **options
    )


__all__ = ["StateRows", "dashboard_queries"]
