"""Run a driver's prepared calls through the Host's runner, over rows in memory.

The runner and its cancel are the production ones. The row is kept here instead
of in a Context, so a driver test reads the end the Host would commit.
"""

import inspect
import json
import math
from collections.abc import Callable
from functools import partial
from itertools import count
from typing import TYPE_CHECKING, Any

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    HandleWorkFailed,
    HandleWorkResult,
    HandleWorkTimedOut,
    PreparedHandleWork,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonObject, validate_json_value
from perdura.abi.notice.message import MessageAuthority
from perdura.infra.runtime.effects.outcomes import work_timed_out_error
from perdura.infra.runtime.effects.running import (
    EffectCall,
    EffectRow,
    HandedOver,
    RunningEffects,
)
from perdura.infra.runtime.effects.unrecorded import unrecorded_call
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.syscall.commands import OperationEnd, RecordSyscallRequest
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
)

from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

if TYPE_CHECKING:
    from helpers.native_run_operation_boundary import NativeRunOperationBoundary


class _Row:
    """The row of one call, with the runner's writes applied in memory."""

    unrecorded = None

    def __init__(self, host: "HandleWorkHost", record: OperationRecord) -> None:
        self._host = host
        self.context_id = record.context_id
        self.operation_id = record.operation_id
        host.records[record.operation_id] = record

    def recorded(self) -> OperationRecord:
        return self._host.records[self.operation_id]

    async def queue(self, work: PreparedHandleWork) -> None:
        """The call is admitted; its row still says that nothing started."""

        del work

    async def start(self, work: PreparedHandleWork | None) -> None:
        del work
        self._write(phase=OperationPhase.EXECUTING)

    async def end(self, end: OperationEnd) -> None:
        self._write(
            phase=OperationPhase.SETTLED,
            outcome=end.outcome,
            result=end.result,
            error=end.error,
            terminal_message_id=MessageId(f"{self.operation_id}:ended"),
            terminal_at=OccurredAt(2),
        )

    def _write(self, **changes: object) -> None:
        self._host.records[self.operation_id] = self.recorded().model_copy(
            update=changes
        )


class HandleWorkHost(UnexpectedRunOwnedOperations):
    """The operations port of a Context whose calls give Handles."""

    def __init__(self) -> None:
        self.records: dict[OperationId, OperationRecord] = {}
        self.running = RunningEffects()
        self._numbers = count(1)

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        return self.records.get(operation_id)

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return tuple(self.records.values())

    async def cancel_handle_work(self, operation_id: OperationId) -> bool:
        return await self.running.cancel(operation_id)

    async def call(
        self,
        prepare: Callable[..., Any],
        name: str,
        arguments: JsonObject,
        ctx,
        *,
        permit: Callable[[Any], object] | None = None,
    ):
        """Prepare and run one call: its value, or the fields of its Handle."""

        operation_id = OperationId(f"call-{next(self._numbers)}")
        ctx.operation_id = operation_id
        prepared = await prepare(arguments, ctx)
        if permit is not None:
            permitted = permit(prepared)
            if inspect.isawaitable(permitted):
                await permitted
        if not isinstance(prepared, PreparedHandleWork):
            try:
                return await prepared.invoke(ctx)
            finally:
                prepared.close()
        # A row holds the placeholder of a secret, as the call's wire form does.
        recorded = json.loads(
            json.dumps(arguments, default=lambda value: value.model_dump(mode="json"))
        )
        row = self._row(
            OperationRecord(
                operation_id=operation_id,
                context_id=ContextId(str(ctx.context_id)),
                run_id=ctx.run_id,
                origin=StepOperationOrigin(step_id=StepId("step")),
                request=SyscallRequest(
                    name=SyscallName(name),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments=recorded,
                ),
                request_message_id=MessageId(f"{operation_id}:requested"),
                requested_at=OccurredAt(1),
                deadline_at=None,
                phase=OperationPhase.REQUEST_COMMITTED,
            ),
        )

        async def body(entry: EffectEntry) -> OperationEnd:
            try:
                if prepared.queue is not None:
                    await entry.queue(prepared)
                    work = await prepared.queue(ctx, partial(entry.start, None))
                else:
                    await entry.start(prepared)
                    assert prepared.begin is not None
                    work = await prepared.begin(ctx)
                entry.hand_over(work)
                return await self._ended(prepared, work, entry, operation_id)
            finally:
                prepared.close()

        answer = await self.running.run(EffectCall(row, body))
        if not isinstance(answer, HandedOver):
            raise TypeError(f"{name} ended before it gave its Handle")
        return answer.handle

    def _row(self, record: OperationRecord):
        return _Row(self, record)

    @staticmethod
    async def _ended(
        prepared: PreparedHandleWork,
        work: HandleWork,
        entry: EffectEntry,
        operation_id: OperationId,
    ) -> OperationEnd:
        limit = prepared.timeout_seconds
        try:
            # product-budget: the limit is the one the prepared call declares
            with anyio.move_on_after(math.inf if limit is None else limit):
                return OperationEnd(
                    outcome=OperationOutcome.SUCCEEDED,
                    result=_recorded_result(await work.run(), entry),
                )
            raise HandleWorkTimedOut(
                limit or 0.0,
                None
                if work.stopped is None
                else work.stopped(OperationOutcome.TIMED_OUT),
            )
        except HandleWorkFailed as failed:
            return OperationEnd(outcome=failed.outcome, error=failed.error)
        except HandleWorkTimedOut as expiry:
            return OperationEnd(
                outcome=OperationOutcome.TIMED_OUT,
                error=expiry.error
                or work_timed_out_error(expiry, operation_id=operation_id),
            )

    async def ended(self, operation_id: object) -> OperationRecord:
        """The row of a call once it has ended."""

        operation = OperationId(str(operation_id))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while (record := self.handle_operation_record(operation)) is None or (
                record.phase is not OperationPhase.SETTLED
            ):
                await anyio.sleep(0.005)
        return record


def _recorded_result(value: object, entry: EffectEntry) -> SyscallResult:
    if isinstance(value, HandleWorkResult):
        if value.shell_execution is not None:
            entry.measured(value.shell_execution)
        value = value.value
    if isinstance(value, SyscallResult):
        return value
    return SyscallResult(value=validate_json_value(value, location="Handle work"))


class NativeHandleWorkHost(HandleWorkHost):
    """The same port over the committed Operations of one native Context."""

    def __init__(self, boundary: "NativeRunOperationBoundary") -> None:
        super().__init__()
        self._boundary = boundary

    def resident_state(self, context_id: ContextId) -> ContextState:
        state, call = self._boundary.resident_state(context_id), unrecorded_call()
        return state if call is None else call.view(state)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> object:
        del deadline
        self._boundary.resident_state(context_id)
        return await self._boundary.family.submit(command)

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        return self._boundary.state.operations.get(operation_id)

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return self._boundary.state.operations.operations

    def _row(self, record: OperationRecord) -> EffectRow:
        template = self._boundary.template
        return EffectRow(
            self,
            record.context_id,
            record.operation_id,
            request=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=record.operation_id,
                context_id=record.context_id,
                run_id=template.run_id,
                origin=StepOperationOrigin(step_id=template.step_id),
                request=record.request,
                message_id=record.request_message_id,
                occurred_at=record.requested_at,
                deadline_at=None,
            ),
            clock=lambda: OccurredAt(10),
            admit=lambda _state, _operation: None,
        )


__all__ = ["HandleWorkHost", "NativeHandleWorkHost"]
