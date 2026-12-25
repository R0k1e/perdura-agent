"""Dashboard queries over a test's own read port."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from perdura.app.context_activity_queries import (
    ContextActivityQueries,
    ContextActivityReadPort,
)
from perdura.app.context_dashboard_queries import (
    ContextDashboardQueries,
    ContextDashboardReadPort,
)
from perdura.app.context_result_queries import ContextResultQueries
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.primitive.identities import OccurredAt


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
    options.setdefault(
        "subscribe_changes",
        LogAdvanceHub(location="test.dashboard_queries").subscribe_changes,
    )
    return ContextDashboardQueries(
        cast("ContextDashboardReadPort", port), clock=clock, **options
    )


__all__ = ["dashboard_queries"]
