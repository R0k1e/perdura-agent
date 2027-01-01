"""Dated receipts over a generated collection of Context stores."""

import asyncio
from datetime import UTC, datetime

from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.primitive.identities import (
    ContextId,
)

from helpers.long_context_reads import call_context

DAY = 86_400
FIRST = datetime(2026, 11, 20, tzinfo=UTC).timestamp()
END = FIRST + 3 * DAY
WORKSPACES = tuple(ContextId(f"workspace-{index:02}") for index in range(1, 31))


async def receipts(query: ContextDashboardQueries, bounds: tuple[float, float] | None):
    call = call_context()
    directory = await query.workspaces(call)
    since, until = (0, END + DAY) if bounds is None else bounds
    overview, *workspaces = await asyncio.gather(
        query.receipts_period(call, since=since, until=until),
        *(
            query.workspace_receipts(
                call,
                row.context_id,
                since=None if bounds is None else since,
                until=None if bounds is None else until,
            )
            for row in directory.items
        ),
    )
    return overview, workspaces
