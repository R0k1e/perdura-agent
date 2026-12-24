"""Dashboard queries over a test's own read port."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, cast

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
from perdura.app.receipt_buckets import ReceiptBuckets
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, MessageId, OccurredAt


class _Snapshots(Protocol):
    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...


class StateReceipts:
    """Receipt reads of a port that serves one complete state and no store."""

    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None:
        del call, state
        return ReceiptWorkHistory()

    async def read_receipt_buckets(
        self: _Snapshots, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptBuckets | None:
        return ReceiptBuckets.from_state(
            await self.snapshot(call, state.record.context_id)
        )

    async def receipt_message_positions(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        identities: tuple[MessageId, ...],
    ) -> dict[MessageId, int]:
        del call, state, identities
        return {}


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


__all__ = ["StateReceipts", "dashboard_queries"]
