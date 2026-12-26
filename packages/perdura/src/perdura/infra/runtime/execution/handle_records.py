"""The records of Handles whose end this process does not decide."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleOperationSubmission,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
)
from perdura.infra.runtime.effects.outcomes import call_taken_back_error
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.kernel.context.rows import (
    OPERATION,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.handle_identity import handle_public_identity
from perdura.kernel.operation.records import (
    NativeOperationRecord,
)
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    handle_command_id,
    record_handle_request,
)
from perdura.primitive.identities import (
    OperationId,
)


@dataclass(frozen=True)
class HandleRecords:
    call: RecordedCall
    cancel_work: Callable[[OperationId], Awaitable[bool]]

    async def submit(self, submission: HandleOperationSubmission) -> None:
        async with self.call.coordinator.held():
            await self._submit_held(submission)

    async def _submit_held(self, submission: HandleOperationSubmission) -> None:
        if submission.host_admission is not None:
            raise ContextAccessDenied("A Web transfer runs as the call that made it")
        await self.call.access.now(self.call.caller)
        invoking, existing = await self.call.read(
            lambda rows: (
                self.call.recorded(rows),
                rows.get(OPERATION, str(submission.operation_id)),
            )
        )
        requested_at = self.call.clock() if existing is None else existing.requested_at
        request = record_handle_request(invoking, submission, requested_at=requested_at)
        if existing is not None:
            if (
                existing.context_id != request.context_id
                or existing.run_id != request.run_id
                or existing.origin != request.origin
                or existing.request != request.request
                or existing.deadline_at != request.deadline_at
                or existing.host_handle_source_operation_id
                != request.host_handle_source_operation_id
            ):
                raise ContextAccessDenied(
                    "Handle submission changed its recorded request"
                )
            if (
                existing.phase is OperationPhase.REQUEST_COMMITTED
                and not submission.defer_start
            ):
                await self.call.submit(self._start(submission.operation_id))
            return
        await self._begin_held(request, starts=not submission.defer_start)

    async def start(self, operation_id: OperationId) -> None:
        """Commit the start of an Operation submitted without one."""

        async with self.call.coordinator.held():
            record = await self.call.read(
                lambda rows: rows.get(OPERATION, str(operation_id))
            )
            if record is None or not self._made(record):
                raise ContextAccessDenied(
                    "Handle start does not match its recorded owner"
                )
            if record.phase is not OperationPhase.REQUEST_COMMITTED:
                raise ContextAccessDenied(
                    "Handle start requires its operation to be unsent"
                )
            await self.call.commands.submit_held(
                self.call.context_id,
                self._start(operation_id),
                deadline=self.call.deadline_factory(),
            )

    def _start(self, operation_id: OperationId) -> Command:
        command_id = handle_command_id(operation_id, "execution-started")
        now = self.call.clock()
        return Command(
            command_id=command_id,
            name=RECORD_OPERATION,
            data=RecordOperation(
                operation_id=operation_id,
                occurred_at=now,
                started=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=now,
                ),
            ),
        )

    async def _begin_held(self, request: RecordSyscallRequest, *, starts: bool) -> None:
        """Commit an Operation this call opened and, unless deferred, its start."""

        command_id = handle_command_id(request.operation_id, "request")
        now = self.call.clock()
        await self.call.submit(
            Command(
                command_id=command_id,
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=request.operation_id,
                    occurred_at=now,
                    request=request,
                    started=RecordSyscallExecutionStarted(
                        operation_id=request.operation_id,
                        message_id=derive_message_id(command_id, 1),
                        occurred_at=now,
                    )
                    if starts
                    else None,
                ),
            )
        )

    def _made(self, record: NativeOperationRecord) -> bool:
        """Whether the code of this call opened that Operation."""

        return (
            record.context_id == self.call.context_id
            and record.run_id is None
            and record.origin == self.call.operation_origin
        )

    async def _end(self, operation_id: OperationId, end: OperationEnd) -> None:
        command_id = handle_command_id(operation_id, end.outcome.value)
        await self.call.commands.submit_held(
            self.call.context_id,
            Command(
                command_id=command_id,
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=operation_id,
                    occurred_at=self.call.clock(),
                    end=end,
                    end_message_id=derive_message_id(command_id, 0),
                ),
            ),
            deadline=self.call.deadline_factory(),
        )

    async def complete(self, completion: HandleCompletion) -> None:
        async with self.call.coordinator.hold():
            record = await self._completed_by(completion)
            if not self._made(record):
                raise ContextAccessDenied(
                    "Handle completion does not match its recorded owner"
                )
            if record.outcome is None:
                await self._end(record.operation_id, _end_of(completion))

    async def complete_earlier(self, completion: HandleCompletion) -> None:
        async with self.call.coordinator.hold():
            await self.call.live_held()
            record = await self._completed_by(completion)
            if record.outcome is None:
                await self._end(record.operation_id, _end_of(completion))

    async def _completed_by(
        self, completion: HandleCompletion
    ) -> NativeOperationRecord:
        record = await self.call.read(
            lambda rows: rows.get(OPERATION, str(completion.operation_id))
        )
        if (
            record is None
            or record.context_id != self.call.context_id
            or record.request.name != completion.operation
            or handle_public_identity(record) != completion.identity
        ):
            raise ContextAccessDenied(
                "Handle completion does not match its recorded Context and request"
            )
        return record

    async def cancel(self, operation_id: OperationId) -> bool:
        """End running Handle work of this Context; its driver checked the call."""

        return await self.cancel_work(operation_id)

    async def take_back(self, operation_id: OperationId) -> bool:
        """End a call of code before a person decided on it, whoever waits for it."""

        def open_call(rows: RowReader) -> NativeOperationRecord | None:
            record = rows.get(OPERATION, str(operation_id))
            if (
                record is None
                or record.context_id != self.call.context_id
                or not isinstance(record.origin, CodeRunOperationOrigin)
            ):
                raise ContextAccessDenied("This Agent made no such call")
            return None if record.phase is OperationPhase.SETTLED else record

        if await self.call.read(open_call) is None:
            return False
        if await self.cancel_work(operation_id):
            return True
        async with self.call.coordinator.hold():
            waiting = await self.call.read(open_call)
            if waiting is None or waiting.phase is not OperationPhase.REQUEST_COMMITTED:
                return False
            await self._end(
                operation_id,
                OperationEnd(
                    outcome=OperationOutcome.CANCELLED,
                    error=call_taken_back_error(operation_id),
                    taken_back=True,
                ),
            )
        return True

    def record(self, operation_id: OperationId) -> OperationRecord | None:
        record = self.call.read_at_once(
            lambda rows: rows.get(OPERATION, str(operation_id))
        )
        return (
            record.public_record()
            if record is not None and record.context_id == self.call.context_id
            else None
        )

    def records(self) -> tuple[OperationRecord, ...]:
        """The Operations of this Context a Handle may still name."""

        return tuple(
            record.public_record()
            for record in self.call.read_at_once(lambda rows: rows.all(OPERATION))
        )


def _end_of(completion: HandleCompletion) -> OperationEnd:
    if isinstance(completion, HandleCompletionWithError):
        return OperationEnd(outcome=completion.status, error=completion.error)
    return OperationEnd(
        outcome=completion.status, result=completion.result, sources=completion.sources
    )
