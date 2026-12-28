"""Bounded structured PythonRuntimeActor for one volatile Run execution attempt."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

import anyio
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.kernel.actor.ref import (
    ActorClosedError,
    ActorMailbox,
    ActorRef,
    ActorRequest,
)
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    StepError,
    StepErroredExit,
    StepExitKind,
)
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
    error_category,
    runtime_failure_limit,
    runtime_failure_origin,
)
from perdura.kernel.execution.step_interruption import StepInterruptedByHostStop
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.commands import RunFail
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
)


class StepExecutor(Protocol):
    """One PythonRuntimeActor-owned execution capability with RAII shutdown."""

    async def execute(
        self,
        directive: ExecuteCommittedStep,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class _PreparedExecution:
    directive: ExecuteCommittedStep
    report: StepExecutionReport
    settled_at: OccurredAt


class PythonRuntimeActorShutdownFailed(RuntimeError):
    """A PythonRuntimeActor-owned mailbox or executor failed during RAII shutdown."""

    def __init__(
        self,
        *,
        mailbox_error: BaseException | None,
        executor_error: BaseException | None,
    ) -> None:
        self.mailbox_error = mailbox_error
        self.executor_error = executor_error
        mailbox_context = (
            "none"
            if mailbox_error is None
            else f"{type(mailbox_error).__name__}: {mailbox_error}"
        )
        executor_context = (
            "none"
            if executor_error is None
            else f"{type(executor_error).__name__}: {executor_error}"
        )
        super().__init__(
            "execution.PythonRuntimeActor.running: owned resource shutdown failed; "
            f"mailbox_error={mailbox_context}; executor_error={executor_context}"
        )


class StepExitNotRecorded(RuntimeError):
    """The parent did not record this Step's exit; the same exit may be retried.

    `refusal` is what the parent raised, so whoever gives up retrying can say
    why the exit was not recorded rather than that it was retried.
    """

    def __init__(self, message: str, *, refusal: Exception) -> None:
        super().__init__(message)
        self.refusal = refusal


class PythonRuntimeActor:
    """Execute one committed Step and return the report supervision records."""

    def __init__(
        self,
        *,
        executor: StepExecutor,
        mailbox_capacity: int,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._executor = executor
        self._clock = clock
        self._mailbox = ActorMailbox[ExecuteCommittedStep, StepExecutionReport](
            actor_name="PythonRuntimeActor",
            capacity=mailbox_capacity,
        )
        self._prepared: dict[MessageId, _PreparedExecution] = {}
        self._committed: dict[MessageId, StepExecutionReport] = {}
        self._shutting_down = False

    @property
    def ref(self) -> ActorRef[ExecuteCommittedStep, StepExecutionReport]:
        return self._mailbox.ref

    @property
    def mailbox_capacity(self) -> int:
        return self._mailbox.capacity

    def settled_at(self, step_started_message_id: MessageId) -> OccurredAt:
        """The clock reading captured when this Step's report was prepared."""

        prepared = self._prepared.get(step_started_message_id)
        if prepared is None:
            raise KeyError(
                "PythonRuntimeActor.settled_at: no prepared Step; "
                f"step_started_message_id={step_started_message_id!r}"
            )
        return prepared.settled_at

    async def _prepare(
        self,
        directive: ExecuteCommittedStep,
        *,
        execution_deadline: LocalDeadline,
    ) -> _PreparedExecution:
        cache_key = directive.step_started_message_id
        prepared = self._prepared.get(cache_key)
        if prepared is not None:
            if prepared.directive != directive:
                raise ValueError(
                    "execution.PythonRuntimeActor: step.started identity was reused with a "
                    "different execution directive; "
                    f"step_started_message_id={cache_key!r}"
                )
            return prepared
        try:
            report = StepExecutionReport.model_validate(
                await self._executor.execute(
                    directive,
                    execution_deadline=execution_deadline,
                )
            )
        except Exception as error:
            if StepInterruptedByHostStop.matches(error):
                raise StepInterruptedByHostStop(str(error)) from error
            report = _executor_failure_report(error)
        prepared_execution = _PreparedExecution(
            directive=directive,
            report=report,
            settled_at=self._clock(),
        )
        self._prepared[cache_key] = prepared_execution
        return prepared_execution

    async def _execute(
        self,
        directive: ExecuteCommittedStep,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        cache_key = directive.step_started_message_id
        committed = self._committed.get(cache_key)
        if committed is not None:
            prepared = self._prepared[cache_key]
            if prepared.directive != directive:
                raise ValueError(
                    "execution.PythonRuntimeActor: committed step.started identity was reused "
                    f"with different data; step_started_message_id={cache_key!r}"
                )
            return committed
        prepared = await self._prepare(
            directive,
            execution_deadline=execution_deadline,
        )
        self._committed[cache_key] = prepared.report
        return prepared.report

    async def _process_request(
        self,
        request: ActorRequest[ExecuteCommittedStep, StepExecutionReport],
    ) -> None:
        if self._shutting_down:
            await request.fail(
                ActorClosedError(
                    "PythonRuntimeActor is shutting down and rejected a buffered Step"
                )
            )
            return
        try:
            report = await self._execute(
                request.input,
                execution_deadline=request.operation_deadline,
            )
        except StepInterruptedByHostStop as interrupted:
            # The caller leaves the Step open; this Actor still serves.
            await request.fail(interrupted)
            return
        except Exception as error:
            await request.fail(error)
            raise
        await request.reply(report)

    async def _serve(self) -> None:
        while True:
            try:
                request = await self._mailbox.receive()
            except (anyio.EndOfStream, anyio.ClosedResourceError):
                return
            await self._process_request(request)

    @classmethod
    @asynccontextmanager
    async def running(
        cls,
        *,
        executor: StepExecutor,
        mailbox_capacity: int,
        clock: Callable[[], OccurredAt],
    ) -> AsyncIterator[PythonRuntimeActor]:
        actor = cls(
            executor=executor,
            mailbox_capacity=mailbox_capacity,
            clock=clock,
        )
        try:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(actor._serve)
                try:
                    yield actor
                finally:
                    actor._shutting_down = True
                    await actor._mailbox.close_ingress()
        finally:
            mailbox_error: BaseException | None = None
            executor_error: BaseException | None = None
            with anyio.CancelScope(shield=True):
                try:
                    await actor._mailbox.close()
                except BaseException as error:
                    mailbox_error = error
                try:
                    await executor.close()
                except BaseException as error:
                    executor_error = error
            if mailbox_error is not None or executor_error is not None:
                shutdown_error = PythonRuntimeActorShutdownFailed(
                    mailbox_error=mailbox_error,
                    executor_error=executor_error,
                )
                raise shutdown_error from executor_error or mailbox_error


def _executor_failure_report(error: Exception) -> StepExecutionReport:
    summary = (
        "PythonRuntimeActor Step execution failed; "
        f"error_type={type(error).__name__} reason={error!s}"
    )
    category = error_category(error)
    return StepExecutionReport(
        exit=StepErroredExit(
            kind=StepExitKind.ERROR,
            error=StepError(
                category=category,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=stated_text_sentence(
                    None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Step"
                ),
                location="execution.PythonRuntimeActor._prepare",
            ),
        ),
        transition=RunFail(
            error=RunFailure(
                category=category,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=stated_text_sentence(
                    None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
                ),
                exit_code=1,
                limit=runtime_failure_limit(error),
            ),
            origin=runtime_failure_origin(error),
        ),
        execution=error.execution if isinstance(error, SandboxCrashError) else None,
    )


__all__ = [
    "PythonRuntimeActor",
    "PythonRuntimeActorShutdownFailed",
    "StepExecutor",
    "StepExitNotRecorded",
]
