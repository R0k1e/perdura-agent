"""The calls this Host runs, each in one task until its Operation has ended."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from anyio import CancelScope, current_time
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    PreparedHandleWork,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    SyscallError,
    operation_outcome_certainty,
)
from perdura.abi.json import JsonObject
from perdura.abi.tool.results import ShellExecutionInterval
from perdura.infra.runtime.effects.outcomes import (
    call_taken_back_error,
    end_not_recorded_error,
    work_stopped_error,
)
from perdura.infra.runtime.effects.unrecorded import (
    UnrecordedCall,
    bind_unrecorded_call,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.delivery.models import DeliveryBreaker
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    OperationPostponed,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallQueued,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import ContextId, OccurredAt, OperationId

_COMMIT_BUDGET_SECONDS = 30.0


class EffectNotAdmitted(Exception):
    """The call may not begin now: its row, its code or its Context moved on."""


class EffectRunsAlready(EffectNotAdmitted):
    """The same call is running, so nothing says that it did not start."""


class EffectContexts(ContextReads, Protocol):
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> object: ...


class EffectRow:
    """The one Operation of a call, and the only writer of its stages.

    `request` is what the first commit records, None for an Operation a commit
    already holds. The Command of the start refuses a call whose code, goal or
    Context has moved on.
    """

    def __init__(
        self,
        contexts: EffectContexts,
        context_id: ContextId,
        operation_id: OperationId,
        *,
        request: RecordSyscallRequest | None,
        clock: Callable[[], OccurredAt],
        gives_handle: bool = True,
    ) -> None:
        self.context_id = context_id
        self.operation_id = operation_id
        self.unrecorded = None if request is None else UnrecordedCall(request)
        self._contexts = contexts
        self._clock = clock
        # Whether its effect may have begun, and how it ended.
        self.started = False
        self.ended: OperationEnd | None = None
        self._gives_handle = gives_handle

    async def queue(self, work: PreparedHandleWork) -> None:
        """Commit that the call is admitted and waits; its start is still open."""

        command_id = derive_syscall_command_id(self.operation_id, "queue")
        now = self._clock()
        try:
            with CancelScope(shield=True):
                await self._write(
                    Command(
                        command_id=command_id,
                        name=RECORD_OPERATION,
                        data=RecordOperation(
                            operation_id=self.operation_id,
                            occurred_at=now,
                            request=self._first_request(),
                            queued=RecordSyscallQueued(
                                operation_id=self.operation_id,
                                message_id=derive_message_id(command_id, 0),
                                limit_seconds=work.stated_seconds,
                            ),
                        ),
                    )
                )
        except (ContextCommandRefused, ValueError) as error:
            raise EffectNotAdmitted(str(error)) from error

    async def start(self, work: PreparedHandleWork | None) -> None:
        """Commit that the effect may begin. It commits once or raises."""

        # A new id for each attempt: a second start is refused by the row's
        # phase, never answered from the receipt of the first.
        command_id = derive_syscall_command_id(self.operation_id, f"start:{uuid4()}")
        now = self._clock()
        returned = work is not None and self._gives_handle
        try:
            with CancelScope(shield=True):
                await self._write(
                    Command(
                        command_id=command_id,
                        name=RECORD_OPERATION,
                        data=RecordOperation(
                            operation_id=self.operation_id,
                            occurred_at=now,
                            request=self._first_request(),
                            started=RecordSyscallExecutionStarted(
                                operation_id=self.operation_id,
                                message_id=derive_message_id(command_id, 0),
                                occurred_at=now,
                                returned_handle=returned,
                                limit_seconds=work.stated_seconds
                                if returned and work is not None
                                else None,
                            ),
                        ),
                    )
                )
        except (ContextCommandRefused, ValueError) as error:
            raise EffectNotAdmitted(str(error)) from error
        self.started = True

    async def end(
        self,
        end: OperationEnd | OperationPostponed,
        *,
        breaker: DeliveryBreaker | None = None,
    ) -> None:
        """Commit the end. An end before the start is the call's only commit."""

        command_id = derive_syscall_command_id(
            self.operation_id,
            # One send may be postponed after several of its attempts.
            "end" if isinstance(end, OperationEnd) else f"postpone:{uuid4()}",
        )
        request = self._first_request()
        try:
            await self._write(
                Command(
                    command_id=command_id,
                    name=RECORD_OPERATION,
                    data=RecordOperation(
                        operation_id=self.operation_id,
                        occurred_at=self._clock(),
                        request=request,
                        end=end,
                        breaker=breaker,
                        end_message_id=derive_message_id(command_id, 0),
                    ),
                )
            )
        except ContextCommandRefused:
            if request is None:
                raise
            # Its code ended before anything of this call was written: there
            # is no Operation to end, and the caller still gets the answer.
        if isinstance(end, OperationEnd):
            self.ended = end

    async def finished(self, result: OperationEnd) -> None:
        """Commit a call that had already happened: request, start and end at once."""

        command_id = derive_syscall_command_id(self.operation_id, "finished")
        now = self._clock()
        await self._write(
            Command(
                command_id=command_id,
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=self.operation_id,
                    occurred_at=now,
                    request=self._first_request(),
                    started=RecordSyscallExecutionStarted(
                        operation_id=self.operation_id,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=now,
                    ),
                    end=result,
                    end_message_id=derive_message_id(command_id, 1),
                ),
            )
        )

    async def has_ended(self) -> bool:
        """Whether a commit wrote an end, whatever the writer was told."""

        recorded = await self._contexts.read(
            self.context_id, lambda rows: rows.get(OPERATION, str(self.operation_id))
        )
        return recorded is None or recorded.phase is OperationPhase.SETTLED

    def _first_request(self) -> RecordSyscallRequest | None:
        call = self.unrecorded
        return None if call is None or call.recorded else call.request

    async def _write(self, command: Command) -> None:
        await self._contexts.submit(
            self.context_id,
            command,
            deadline=LocalDeadline(current_time() + _COMMIT_BUDGET_SECONDS),
        )
        if self.unrecorded is not None:
            self.unrecorded.recorded = True


@dataclass(frozen=True)
class EffectCall:
    """One call to run: its row, and what produces its end."""

    row: EffectRow
    body: Callable[[EffectEntry], Awaitable[OperationEnd]]


@dataclass(frozen=True)
class HandedOver:
    """The call answered with a Handle; its Operation still runs."""

    handle: JsonObject


type EffectAnswer = HandedOver | OperationEnd


class _Running:
    """One running call: the entry its driver reports to, and its scope."""

    def __init__(self, row: EffectRow) -> None:
        self.row = row
        self.scope = CancelScope()
        self.answer: asyncio.Future[EffectAnswer] = (
            asyncio.get_running_loop().create_future()
        )
        self.task: asyncio.Task[None] | None = None
        self.work: HandleWork | None = None
        self.cancelled_by_agent = False
        self.shell_execution: ShellExecutionInterval | None = None
        self.sources: tuple[SourceRead, ...] = ()

    async def start(self, work: PreparedHandleWork | None) -> None:
        await self.row.start(work)

    async def queue(self, work: PreparedHandleWork) -> None:
        await self.row.queue(work)

    def certainty(self, outcome: OperationOutcome) -> OperationOutcomeCertainty:
        return operation_outcome_certainty(
            OperationPhase.SETTLED, outcome, started=self.row.started
        )

    def hand_over(self, work: HandleWork) -> None:
        self.work = work
        self._answer(HandedOver({"operation_id": self.row.operation_id, **work.handle}))

    def measured(self, interval: ShellExecutionInterval) -> None:
        self.shell_execution = interval

    def taken_back(self) -> None:
        self.cancelled_by_agent = True

    def read_from(self, sources: tuple[SourceRead, ...]) -> None:
        self.sources = sources

    def stated(self, outcome: OperationOutcome, error: SyscallError) -> OperationEnd:
        """The driver's own words for work the runtime stopped, when it has any."""

        if self.work is not None and self.work.stopped is not None:
            error = self.work.stopped(outcome)
        return OperationEnd(
            outcome=outcome, error=error, shell_execution=self.shell_execution
        )

    def _answer(self, answer: EffectAnswer) -> None:
        if not self.answer.done():
            self.answer.set_result(answer)

    async def run(self, call: EffectCall) -> None:
        end: OperationEnd | None = None
        try:
            with self.scope:
                if self.row.unrecorded is None:
                    end = await call.body(self)
                else:
                    with bind_unrecorded_call(self.row.unrecorded):
                        end = await call.body(self)
            # From here the effect is over and nothing cancels its end.
            if end is None and self.cancelled_by_agent:
                end = self.stated(
                    OperationOutcome.CANCELLED,
                    work_stopped_error(self.row.operation_id)
                    if self.row.started
                    else call_taken_back_error(self.row.operation_id),
                )
            if end is None:
                # Its code, its Context or the Host stopped. What stopped it
                # settles the row, because only that knows nothing goes on.
                self.answer.cancel()
                return
            self._answer(await self._ended(end))
        except BaseException as error:
            if self.answer.done():
                raise
            self.answer.set_exception(error)

    async def _ended(self, end: OperationEnd) -> OperationEnd:
        if self.cancelled_by_agent:
            end = end.model_copy(update={"taken_back": True})
        if end.shell_execution is None and self.shell_execution is not None:
            end = end.model_copy(update={"shell_execution": self.shell_execution})
        if self.sources and end.outcome is OperationOutcome.SUCCEEDED:
            end = end.model_copy(update={"sources": self.sources})
        try:
            await self.row.end(end)
            return end
        except Exception as error:
            ended = not self.row.started or await self.row.has_ended()
            if ended and self.work is not None:
                # The work's own Command recorded the end with what it changed.
                return end
            if ended:
                raise
            # A Handle must not wait forever for a result nothing could write.
            logger.warning(
                "[effects] the end of a call could not be recorded; "
                "operation_id={} exception_type={}",
                self.row.operation_id,
                type(error).__qualname__,
            )
            lost = OperationEnd(
                outcome=OperationOutcome.OUTCOME_UNKNOWN,
                error=end_not_recorded_error(error, operation_id=self.row.operation_id),
            )
            await self.row.end(lost)
            return lost


class RunningEffects:
    """Every call this Host runs, by its Operation id."""

    def __init__(self) -> None:
        self._running: dict[OperationId, _Running] = {}

    def owns(self, context_id: ContextId, operation_id: OperationId) -> bool:
        running = self._running.get(operation_id)
        return running is not None and running.row.context_id == context_id

    def gave_handle(self, operation_id: OperationId) -> bool:
        """Whether this call answered with its Handle and works on."""

        running = self._running.get(operation_id)
        return running is not None and running.work is not None

    async def join(self, operation_id: OperationId) -> EffectAnswer | None:
        """The answer of a call that runs already, None when none does."""

        running = self._running.get(operation_id)
        return None if running is None else await asyncio.shield(running.answer)

    async def run(self, call: EffectCall) -> EffectAnswer:
        """Run a call and wait for its answer: its end, or its Handle.

        A caller that stops waiting stops a call that has given no Handle.
        """

        operation_id = call.row.operation_id
        if operation_id in self._running:
            raise EffectRunsAlready("This Operation runs already")
        running = self._running[operation_id] = _Running(call.row)
        running.task = asyncio.create_task(
            running.run(call), name=f"effect-{operation_id}"
        )
        running.task.add_done_callback(lambda task: self._forget(operation_id, task))
        try:
            return await asyncio.shield(running.answer)
        except asyncio.CancelledError:
            if running.work is None:
                await self._stop(running)
            raise

    async def cancel(self, operation_id: OperationId) -> bool:
        """End handed-over work, or a call that has not started, as cancelled.

        False when it had ended, or runs without a Handle.
        """

        running = self._running.get(operation_id)
        if running is None or (running.work is None and running.row.started):
            return False
        running.cancelled_by_agent = True
        await self._stop(running)
        ended = running.row.ended
        return ended is not None and ended.outcome is OperationOutcome.CANCELLED

    async def release_context(self, context_id: ContextId) -> None:
        """Stop the calls of one Context and write no end for them."""

        stopping = [
            running
            for running in self._running.values()
            if running.row.context_id == context_id
        ]
        for running in stopping:
            running.scope.cancel()
        for running in stopping:
            await self._stop(running)

    @staticmethod
    async def _stop(running: _Running) -> None:
        running.scope.cancel()
        if running.task is not None:
            with CancelScope(shield=True):
                await asyncio.wait({running.task})

    def _forget(self, operation_id: OperationId, task: asyncio.Task[None]) -> None:
        self._running.pop(operation_id, None)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.opt(exception=error).warning(
                "[effects] a call ended unrecorded; operation_id={}", operation_id
            )


__all__ = [
    "EffectAnswer",
    "EffectCall",
    "EffectContexts",
    "EffectNotAdmitted",
    "EffectRow",
    "EffectRunsAlready",
    "HandedOver",
    "RunningEffects",
]
