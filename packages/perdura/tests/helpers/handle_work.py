"""Run a driver's prepared calls through the Host's runner, over rows in memory.

The runner and its cancel are the production ones. The row is kept here instead
of in a Context, so a driver test reads the end the Host would commit.
"""

import inspect
import json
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
    HandleWorkTimedOut,
    PreparedHandleWork,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.infra.runtime.effects.outcomes import work_timed_out_error
from perdura.infra.runtime.effects.running import (
    EffectCall,
    EffectRow,
    HandedOver,
    RunningEffects,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.command import Command
from perdura.kernel.syscall.commands import OperationEnd, RecordSyscallRequest
from perdura.kernel.vfs.dispatcher import finished_work
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

if TYPE_CHECKING:
    from helpers.code_call_operations import CodeCallContext


class HandleWorkRow:
    """The row of one call, with the runner's writes applied in memory."""

    unrecorded = None

    def __init__(self, host: "HandleWorkHost", record: OperationRecord) -> None:
        self._host = host
        self.context_id = record.context_id
        self.operation_id = record.operation_id
        # What the runner reads back of a call it stops.
        self.started = False
        self.ended: OperationEnd | None = None
        host.records[record.operation_id] = record

    def recorded(self) -> OperationRecord:
        return self._host.records[self.operation_id]

    async def queue(self, work: PreparedHandleWork) -> None:
        """The call is admitted; its row still says that nothing started."""

        del work

    async def start(self, work: PreparedHandleWork | None) -> None:
        del work
        self.started = True
        self._write(phase=OperationPhase.EXECUTING)

    async def end(self, end: OperationEnd) -> None:
        if await self.has_ended():
            raise ContextCommandRefused("The call has already ended")
        self.ended = end
        self._write(
            phase=OperationPhase.SETTLED,
            outcome=end.outcome,
            result=end.result,
            error=end.error,
            terminal_message_id=MessageId(f"{self.operation_id}:ended"),
            terminal_at=OccurredAt(2),
        )

    async def has_ended(self) -> bool:
        return self.recorded().phase is OperationPhase.SETTLED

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
                # Code names no Run; only a released Step did.
                origin=StepOperationOrigin(step_id=StepId("step"))
                if ctx.run_id is not None
                else CodeRunOperationOrigin(claim_message_id=MessageId("code-claim")),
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
        return HandleWorkRow(self, record)

    @staticmethod
    async def _ended(
        prepared: PreparedHandleWork,
        work: HandleWork,
        entry: EffectEntry,
        operation_id: OperationId,
    ) -> OperationEnd:
        try:
            result = await finished_work(work, prepared.timeout_seconds, entry)
            return OperationEnd(outcome=OperationOutcome.SUCCEEDED, result=result)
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


class StoredHandleWorkHost(HandleWorkHost):
    """The same port over the Operations of one stored Context.

    The rows are written by the Host's own writer, for code that is running.
    The Host that recovers lost work reads and submits through the same ports.
    """

    def __init__(self, code: "CodeCallContext") -> None:
        super().__init__()
        self._code = code

    async def read(self, context_id: ContextId, question):
        return await self._code.read(context_id, question)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> object:
        del deadline
        return await self._code.held.submit(context_id, command)

    def command_time(self) -> OccurredAt:
        return OccurredAt(10_000)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        record = self._code.read_at_once(
            self._code.context_id,
            lambda rows: rows.get(OPERATION, str(operation_id)),
        )
        return None if record is None else record.public_record()

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return tuple(
            record.public_record()
            for record in self._code.read_at_once(
                self._code.context_id, lambda rows: rows.all(OPERATION)
            )
        )

    def _row(self, record: OperationRecord) -> EffectRow:
        return EffectRow(
            self,
            record.context_id,
            record.operation_id,
            request=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=record.operation_id,
                context_id=record.context_id,
                run_id=None,
                origin=CodeRunOperationOrigin(
                    claim_message_id=self._code.claim.claim_id
                ),
                request=record.request,
                message_id=record.request_message_id,
                occurred_at=record.requested_at,
                deadline_at=None,
            ),
            clock=lambda: OccurredAt(self._code.held.time),
        )


__all__ = ["HandleWorkHost", "StoredHandleWorkHost"]
