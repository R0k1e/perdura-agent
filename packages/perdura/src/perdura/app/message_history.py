"""Operator reads of the one definition-independent actor Message history."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    UnauthenticatedBoundaryError,
    boundary_result,
)
from perdura.primitive.identities import ContextId, LogPosition
from returns.result import Failure, Result

MAX_HISTORY_PAGE_SIZE = 200


class MessageHistoryReadPort(Protocol):
    async def instance(
        self, call: BoundaryCallContext, *, after: LogPosition, limit: int
    ) -> MessageHistoryPage: ...
    async def context(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageHistoryPage: ...


class MessageHistoryApplicationService(Protocol):
    async def instance(
        self, call: BoundaryCallContext, *, after: LogPosition, limit: int
    ) -> Result[MessageHistoryPage, BoundaryError]: ...
    async def context(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        after: LogPosition,
        limit: int,
    ) -> Result[MessageHistoryPage, BoundaryError]: ...


class MessageHistoryUseCases:
    def __init__(self, reads: MessageHistoryReadPort) -> None:
        self._reads = reads

    async def _read(
        self,
        call: BoundaryCallContext,
        *,
        after: LogPosition,
        limit: int,
        operation: Callable[[], Awaitable[MessageHistoryPage]],
    ) -> Result[MessageHistoryPage, BoundaryError]:
        if call.principal_id is None:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(message="Authentication is required.")
                )
            )

        async def read() -> MessageHistoryPage:
            if after < 0 or not 1 <= limit <= MAX_HISTORY_PAGE_SIZE:
                raise ValueError(
                    "Message history requires a nonnegative cursor and a bounded page limit"
                )
            return await operation()

        return await boundary_result(read)

    async def instance(
        self, call: BoundaryCallContext, *, after: LogPosition, limit: int
    ) -> Result[MessageHistoryPage, BoundaryError]:
        return await self._read(
            call,
            after=after,
            limit=limit,
            operation=lambda: self._reads.instance(call, after=after, limit=limit),
        )

    async def context(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        after: LogPosition,
        limit: int,
    ) -> Result[MessageHistoryPage, BoundaryError]:
        return await self._read(
            call,
            after=after,
            limit=limit,
            operation=lambda: self._reads.context(
                call, context_id, after=after, limit=limit
            ),
        )
