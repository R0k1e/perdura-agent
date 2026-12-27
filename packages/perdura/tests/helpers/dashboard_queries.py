"""Dashboard queries over a test's own read port."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from perdura.abi.tool.availability import AgentRole
from perdura.app.closed_child_figures import (
    CLOSED_CHILD_FIGURES_LIMIT,
    ClosedChildFiguresCache,
)
from perdura.app.context_activity_queries import (
    ContextActivityQueries,
    ContextActivityReadPort,
)
from perdura.app.context_dashboard_queries import (
    ContextDashboardQueries,
    ContextDashboardReadPort,
)
from perdura.app.context_result_queries import ContextResultQueries
from perdura.kernel.actor.log_advance import ContextChangeSubscription, LogAdvanceHub
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reads import ContextRows
from perdura.primitive.identities import ContextId, OccurredAt

from helpers.held_contexts import HeldContext, StatedFacts


class _NoActivity:
    """The activity of a Context whose log holds nothing."""

    async def read[AnswerT](
        self,
        call: object,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        return HeldContext(
            ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                instructions="Nothing yet",
            )
        ).ask(question, facts=StatedFacts())


def dashboard_queries(
    port: object, *, clock: Callable[[], OccurredAt], **options: object
) -> ContextDashboardQueries:
    """Build the queries with an empty activity log unless the test gives one."""

    options.setdefault("result_queries", ContextResultQueries(port, clock=clock))
    options.setdefault(
        "activity_queries",
        ContextActivityQueries(cast("ContextActivityReadPort", _NoActivity())),
    )
    subscribe_changes = cast(
        "Callable[[], ContextChangeSubscription] | None",
        options.pop("subscribe_changes", None),
    )
    limit = cast(
        "int", options.pop("closed_child_cache_limit", CLOSED_CHILD_FIGURES_LIMIT)
    )
    options.setdefault(
        "closed_children",
        ClosedChildFiguresCache(
            (
                LogAdvanceHub(location="test.dashboard_queries").subscribe_changes
                if subscribe_changes is None
                else subscribe_changes
            )(),
            limit=limit,
        ),
    )
    return ContextDashboardQueries(
        cast("ContextDashboardReadPort", port), clock=clock, **options
    )


__all__ = ["dashboard_queries"]
