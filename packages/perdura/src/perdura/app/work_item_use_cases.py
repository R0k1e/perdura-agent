"""Delegate a task to a Context through the Public API and read its result.

A delegated task is one message plus the WorkItem the Context owns, created
in the transaction that receives it. Its result is what the Context passes to
``complete(result=...)``; a failed or abandoned WorkItem carries its note.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from time import monotonic
from typing import Protocol

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    MutationCallContext,
    TimeoutBoundaryError,
    boundary_result,
)
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_delegation import operator_delegation
from perdura.app.context_row_reads import OperatorRowReads
from perdura.app.reclaimed_workspace_reopening import (
    OperatorWorkspaceSenders,
    deliver_to_workspace,
)
from perdura.contracts.public.work_items import (
    WorkItemDelegated,
    WorkItemDelegateRequest,
    WorkItemResultView,
)
from perdura.kernel.context.delegation import ReceiveDelegation
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.rows import WORK_ITEM
from perdura.kernel.context.work.end_rows import last_end
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, OccurredAt, WorkItemId
from returns.result import Failure, Result


class WorkItemRuntime(OperatorRowReads, Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    def new_deadline(self) -> LocalDeadline: ...
    def command_time(self) -> OccurredAt: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...
    async def submit(
        self,
        call_context: MutationCallContext,
        context_id: ContextId,
        command: Command,
    ) -> AppendReceipt: ...


class WorkItemApplicationService(Protocol):
    async def delegate(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: WorkItemDelegateRequest,
    ) -> Result[WorkItemDelegated, BoundaryError]: ...

    async def get(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
        *,
        wait: bool = False,
    ) -> Result[WorkItemResultView, BoundaryError]: ...


def _reading(rows: RowReader, work_item_id: WorkItemId) -> WorkItemResultView:
    item = rows.get(WORK_ITEM, str(work_item_id))
    if item is None:
        raise LookupError("No such WorkItem in this Context")
    ended = last_end(rows, work_item_id)
    returned = None if ended is None else ended.returned
    return WorkItemResultView(
        context_id=item.context_id,
        work_item_id=item.work_item_id,
        task=item.goal,
        phase=item.phase.value,
        outcome=None if ended is None or not item.phase.is_terminal else ended.outcome,
        result=None if returned is None else returned.value,
        note=None if ended is None else ended.cancellation_note,
        progress=item.progress,
        files=() if ended is None else ended.files,
    )


class WorkItemUseCases:
    def __init__(
        self,
        *,
        runtime: WorkItemRuntime,
        reopen_reclaimed: OperatorWorkspaceSenders | None = None,
    ) -> None:
        self._runtime = runtime
        self._reopen_reclaimed = reopen_reclaimed

    async def delegate(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: WorkItemDelegateRequest,
    ) -> Result[WorkItemDelegated, BoundaryError]:
        async def write() -> WorkItemDelegated:
            command = operator_delegation(
                context_id,
                task=request.task,
                done_when=request.done_when,
                returns=request.returns,
                inputs=request.inputs,
                idempotency_key=call.idempotency_key,
                occurred_at=self._runtime.command_time(),
            )
            if not isinstance(command.data, ReceiveDelegation):
                raise TypeError("Operator delegation builds a receive command")
            work_item_id = command.data.work_item_id

            async def admit() -> tuple[bool, ContextId | None]:
                held = await self._runtime.read(
                    call.call,
                    context_id,
                    lambda rows: rows.get(WORK_ITEM, str(work_item_id)) is not None,
                )
                # A repeated request reopens nothing.
                return held, None if held else context_id

            async def deliver(
                held: bool, _restored: ContextNow | None
            ) -> WorkItemDelegated:
                if not held:
                    await self._runtime.submit(call, context_id, command)
                return WorkItemDelegated(
                    context_id=context_id, work_item_id=work_item_id
                )

            return await deliver_to_workspace(
                self._runtime.hold,
                None
                if self._reopen_reclaimed is None
                else self._reopen_reclaimed.sender(call),
                admit,
                deliver,
            )

        return await boundary_result(write)

    async def get(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
        *,
        wait: bool = False,
    ) -> Result[WorkItemResultView, BoundaryError]:
        async def read() -> WorkItemResultView:
            async with self._runtime.hold():
                return await self._runtime.read(
                    call, context_id, lambda rows: _reading(rows, work_item_id)
                )

        if not wait:
            return await boundary_result(read)

        async def observe() -> WorkItemResultView:
            # Authenticate before subscribing; subscribe before reading so an
            # end committed in between cannot be missed.
            await read()
            subscription = self._runtime.subscribe(context_id)
            try:
                while True:
                    item = await read()
                    if WorkPhase(item.phase).is_terminal:
                        return item
                    await subscription.receive()
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()

        waited: Result[WorkItemResultView, BoundaryError] | None = None
        deadline = self._runtime.new_deadline()
        with anyio.move_on_after(deadline.remaining_seconds(monotonic())):
            waited = await boundary_result(observe)
        if waited is None:
            return Failure(
                TimeoutBoundaryError(
                    problem=BoundaryProblem(
                        message="The WorkItem has not ended within the wait deadline"
                    )
                )
            )
        return waited


__all__ = ["WorkItemApplicationService", "WorkItemUseCases"]
