"""Record complete model/source inputs through the canonical Syscall aggregate."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

import anyio
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_stream_liveness import ProviderRequestStopped
from perdura.app.context_actor_access import ContextActorAccess
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL, PARSER_VERSION
from perdura.kernel.execution.step_interruption import StepInterruptedByHostStop
from perdura.kernel.execution.step_prompt_record import (
    definition_segment_digest,
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import OperationDeadline, create_local_deadline
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from returns.result import Failure, Result


class UncommittedStepInputProvider(Protocol):
    """Perform one real model completion effect."""

    async def prepare(self, execution: CommittedStepExecution) -> None: ...

    async def produce(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, SyscallError]: ...


class RecordedStepInputBlocked(RuntimeError):
    """A requested Step input has no terminal outcome after ownership loss."""


class RecordedStepInputFailed(RuntimeError):
    """A recorded completion/source effect reached one failed terminal outcome."""

    def __init__(self, error: SyscallError) -> None:
        self.error = error
        super().__init__(error.developer.summary)


class RecordedStepInputResolver:
    """Commit request, perform once, and reuse its exact settled outcome."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        access: ContextActorAccess,
        provider: UncommittedStepInputProvider,
        clock: Callable[[], OccurredAt],
        settlement_timeout_seconds: float,
    ) -> None:
        self._context_id = context_id
        self._run_id = run_id
        self._access = access
        self._provider = provider
        self._clock = clock
        self._settlement_timeout_seconds = settlement_timeout_seconds

    async def prepare(self, execution: CommittedStepExecution) -> None:
        if await self.resolve_recorded_if_present(execution) is None:
            await self._provider.prepare(execution)

    async def resolve(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: OperationDeadline | None,
        execution_deadline: LocalDeadline,
    ) -> ModelCompletion:
        self._require_execution(execution)
        operation_id = OperationId(
            derive_operation_id(
                step_id=str(execution.step_id),
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        )
        current = self._access.resident_state(self._context_id)
        existing = current.operations.get(operation_id)
        if existing is not None:
            return self._recorded_outcome(existing, operation_id, execution.step_id)

        request_command_id = _command_id(operation_id, "request")
        retained_input = snapshot.model_dump(mode="json")
        definition = recorded_definition_segment(snapshot)
        digest = definition_segment_digest(definition)
        stored_definition = (
            None if digest is None else current.prompt_definitions.get(digest)
        )
        persisted_definition = (
            None
            if definition is None or stored_definition is not None
            else definition.model_dump(mode="json")
        )
        await self._access.submit(
            self._context_id,
            Command(
                command_id=request_command_id,
                name=RECORD_STEP_DECISION_REQUEST,
                data=RecordStepDecisionRequest(
                    operation_id=operation_id,
                    context_id=self._context_id,
                    run_id=execution.run.invocation.run_id,
                    origin=StepOperationOrigin(step_id=execution.step_id),
                    request=_request(execution),
                    retained_input_sha256=digest_retained_input(retained_input),
                    prompt=derive_step_prompt_record(
                        snapshot,
                        step_id=execution.step_id,
                    ),
                    definition=persisted_definition,
                    message_id=derive_message_id(request_command_id, 0),
                    occurred_at=self._clock(),
                    deadline_at=None if deadline is None else deadline.deadline_at,
                ),
            ),
            deadline=create_local_deadline(self._settlement_timeout_seconds),
        )
        execution_command_id = _command_id(operation_id, "execution-started")
        await self._access.submit(
            self._context_id,
            Command(
                command_id=execution_command_id,
                name=RECORD_SYSCALL_EXECUTION_STARTED,
                data=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=derive_message_id(execution_command_id, 0),
                    occurred_at=self._clock(),
                ),
            ),
            deadline=create_local_deadline(self._settlement_timeout_seconds),
        )
        try:
            step_input_result = await self._provider.produce(
                execution,
                snapshot,
                execution_deadline,
            )
        except ProviderRequestStopped:
            # The stop ended the provider wait: a retry it cut short and an
            # attempt it ended are not the provider's answer. The operation
            # stays started for restart recovery.
            raise StepInterruptedByHostStop(
                "RecordedStepInputResolver: the host stop ended the model "
                f"request; operation_id={operation_id!r} "
                f"step_id={execution.step_id!r}"
            ) from None
        if isinstance(step_input_result, Failure):
            recorded_error = await self._record_failure(
                operation_id,
                step_input_result.failure(),
            )
            raise RecordedStepInputFailed(recorded_error)
        step_input = step_input_result.unwrap()
        if execution_deadline.remaining_seconds(anyio.current_time()) <= 0.0:
            recorded_error = await self._record_failure(
                operation_id,
                _operation_deadline_expired_error(step_input),
            )
            raise RecordedStepInputFailed(recorded_error)
        success_command_id = _command_id(operation_id, "success")
        await self._access.submit(
            self._context_id,
            Command(
                command_id=success_command_id,
                name=RECORD_SYSCALL_SUCCESS,
                data=RecordSyscallSuccess(
                    operation_id=operation_id,
                    result=SyscallResult(
                        value=step_input.model_dump(mode="json"),
                    ),
                    message_id=derive_message_id(success_command_id, 0),
                    occurred_at=self._clock(),
                    visible_name=None,
                    visible_schema_version=None,
                    visible_message_id=None,
                    visible_payload={},
                ),
            ),
            deadline=create_local_deadline(self._settlement_timeout_seconds),
        )
        committed = self._access.resident_state(self._context_id).operations.require(
            operation_id
        )
        return recorded_step_input_from_operation(committed)

    async def resolve_recorded_if_present(
        self,
        execution: CommittedStepExecution,
    ) -> ModelCompletion | None:
        """Return the already-committed decision input, or None on a cache miss.

        Lets the runtime skip prompt rendering when the Step already has a
        committed decision, since the recorded outcome ignores any freshly
        rendered snapshot.
        """

        self._require_execution(execution)
        operation_id = OperationId(
            derive_operation_id(
                step_id=str(execution.step_id),
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        )
        existing = self._access.resident_state(self._context_id).operations.get(
            operation_id
        )
        if existing is None:
            return None
        return self._recorded_outcome(existing, operation_id, execution.step_id)

    def _require_execution(self, execution: CommittedStepExecution) -> None:
        invocation = execution.run.invocation
        if (
            invocation.context_id != self._context_id
            or invocation.run_id != self._run_id
        ):
            raise ValueError("Recorded decision belongs to another Context or Run")

    def _recorded_outcome(
        self,
        existing: OperationRecord,
        operation_id: OperationId,
        step_id: StepId,
    ) -> ModelCompletion:
        if (
            existing.context_id != self._context_id
            or existing.run_id != self._run_id
            or existing.origin != StepOperationOrigin(step_id=step_id)
        ):
            raise ValueError("Recorded decision operation provenance differs")
        if existing.phase is OperationPhase.REQUEST_COMMITTED:
            raise RecordedStepInputBlocked(
                "RecordedStepInputResolver: input outcome is unknown after "
                f"ownership loss; operation_id={operation_id!r} step_id={step_id!r}"
            )
        if existing.outcome is OperationOutcome.FAILED:
            error = existing.error
            if error is None:
                raise RuntimeError(
                    "RecordedStepInputResolver: failed operation has no error; "
                    f"operation_id={operation_id!r}"
                )
            raise RecordedStepInputFailed(error)
        return recorded_step_input_from_operation(existing)

    async def _record_failure(
        self,
        operation_id: OperationId,
        error: SyscallError,
    ) -> SyscallError:
        failure_command_id = _command_id(operation_id, "failure")
        await self._access.submit(
            self._context_id,
            Command(
                command_id=failure_command_id,
                name=RECORD_SYSCALL_FAILURE,
                data=RecordSyscallFailure(
                    operation_id=operation_id,
                    error=error,
                    message_id=derive_message_id(failure_command_id, 0),
                    occurred_at=self._clock(),
                    visible_name=None,
                    visible_schema_version=None,
                    visible_message_id=None,
                    visible_payload={},
                ),
            ),
            deadline=create_local_deadline(self._settlement_timeout_seconds),
        )
        return error


def _request(execution: CommittedStepExecution) -> SyscallRequest:
    """The compact request the operation record stores.

    The prompt the Provider received is the request Message's own retained
    input, not an argument of the record: an operation record is rewritten on
    every phase change, and a request that carried the prompt would be
    rewritten with it.
    """

    model_id = execution.run.effective_model_id
    driver = (
        execution.run.driver
        if model_id is None
        else execution.run.driver.model_copy(update={"model_id": model_id})
    )
    return SyscallRequest(
        name=MODEL_INFER_SYSCALL,
        result_authority=MessageAuthority.RUNTIME,
        arguments={
            "driver": driver.model_dump(mode="json"),
            "parser_version": PARSER_VERSION,
        },
    )


def _command_id(operation_id: OperationId, stage: str) -> CommandId:
    return CommandId(f"syscall:{operation_id}:{stage}")


def _operation_deadline_expired_error(late: ModelCompletion) -> SyscallError:
    """The completion arrived too late to be used, but the provider billed it."""
    return SyscallError(
        category=SyscallErrorCategory.TIMEOUT,
        code=SyscallErrorCode("operation_deadline_expired"),
        developer=DeveloperDiagnostic(
            summary="Model inference failed after provider reliability processing"
        ),
        agent_sentence=stated_text_sentence(
            None,
            "Model inference failed after provider reliability processing",
            FailureClause.DID_NOT_COMPLETE,
            subject="This call",
        ),
        details={
            "location": "RecordedStepInputResolver.resolve",
            "timeout_owner": "operation_deadline",
            "timeout_reason": "completion_returned_after_deadline",
        },
        usage=late.usage,
        prior_attempts=late.prior_attempts,
        provider_called=True,
    )


def recorded_step_input_from_operation(
    operation: OperationRecord,
) -> ModelCompletion:
    """Decode one exact succeeded model completion."""

    if operation.request.name != MODEL_INFER_SYSCALL:
        raise ValueError(
            "recorded_step_input_from_operation: unsupported Step input operation; "
            f"operation_id={operation.operation_id!r} name={operation.request.name!r}"
        )
    if operation.outcome is not OperationOutcome.SUCCEEDED or operation.result is None:
        raise ValueError(
            "recorded_step_input_from_operation: ModelCompletion requires a "
            "succeeded model.infer operation; "
            f"operation_id={operation.operation_id!r} phase={operation.phase.value!r}"
        )
    return ModelCompletion.model_validate(operation.succeeded_result.value)


__all__ = [
    "RecordedStepInputBlocked",
    "RecordedStepInputFailed",
    "RecordedStepInputResolver",
    "UncommittedStepInputProvider",
    "recorded_step_input_from_operation",
]
