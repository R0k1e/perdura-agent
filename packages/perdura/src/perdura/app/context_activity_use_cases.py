"""Operator ingress for the canonical Context activity projection."""

from typing import Protocol

from perdura.abi.plugin.events import SubscriptionId
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    UnauthenticatedBoundaryError,
    boundary_result,
)
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.contracts.dashboard.activity import (
    DashboardGlobalActivityCursor,
    DashboardGlobalActivityPage,
    DashboardWorkActivityFilter,
    DashboardWorkActivityPage,
)
from perdura.primitive.identities import ContextId, WorkItemId
from returns.result import Failure, Result


class ContextActivityApplicationService(Protocol):
    async def page(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK,
        work_item_id: WorkItemId | None = None,
        event_id: SubscriptionId | None = None,
        since: float | None = None,
        until: float | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Result[DashboardWorkActivityPage, BoundaryError]: ...

    async def global_page(
        self,
        call: BoundaryCallContext,
        *,
        filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK,
        since: float | None = None,
        until: float | None = None,
        workspace_id: ContextId | None = None,
        cursor: DashboardGlobalActivityCursor | None = None,
        limit: int = 50,
    ) -> Result[DashboardGlobalActivityPage, BoundaryError]: ...


class ContextActivityUseCases:
    def __init__(self, queries: ContextActivityQueries) -> None:
        self._queries = queries

    async def page(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK,
        work_item_id: WorkItemId | None = None,
        event_id: SubscriptionId | None = None,
        since: float | None = None,
        until: float | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Result[DashboardWorkActivityPage, BoundaryError]:
        if call.principal_id is None:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(message="Authentication is required.")
                )
            )
        return await boundary_result(
            lambda: self._queries.page(
                call,
                context_id,
                filter=filter,
                work_item_id=work_item_id,
                event_id=event_id,
                since=since,
                until=until,
                cursor=cursor,
                limit=limit,
            )
        )

    async def global_page(
        self,
        call: BoundaryCallContext,
        *,
        filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK,
        since: float | None = None,
        until: float | None = None,
        workspace_id: ContextId | None = None,
        cursor: DashboardGlobalActivityCursor | None = None,
        limit: int = 50,
    ) -> Result[DashboardGlobalActivityPage, BoundaryError]:
        if call.principal_id is None:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(message="Authentication is required.")
                )
            )
        return await boundary_result(
            lambda: self._queries.global_page(
                call,
                workspace_id=workspace_id,
                filter=filter,
                since=since,
                until=until,
                cursor=cursor,
                limit=limit,
            )
        )
