"""Canonical Syscall facts and the deterministic operations reducer."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Annotated

from perdura.abi.execution.native_admission import NativeOperationAdmission
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallError,
    SyscallRequest,
    SyscallResult,
    require_run_id,
    validate_operation_run_owner,
)
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageAuthority,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.tool.handle_ready import HandlePublicIdentity
from perdura.abi.tool.results import ShellExecutionInterval
from perdura.kernel.delivery.models import DeliveryError, OutboundDelivery
from perdura.kernel.execution.agent_prompt_segments import RetainedDefinitionSegment
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.legacy.steps import StepPromptRecord
from perdura.kernel.operation.lifecycle import (
    transition_operation,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    NativeOperationState,
    validate_native_source,
)
from perdura.kernel.operation.result_storage import ResultValueRef
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, RunId
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

SYSCALL_REQUESTED = parse_message_name("syscall.requested")
SYSCALL_AUTHORIZATION_NOTED = parse_message_name("syscall.authorization_noted")
SYSCALL_QUEUED = parse_message_name("syscall.queued")
SYSCALL_EXECUTION_STARTED = parse_message_name("syscall.execution_started")
SYSCALL_POSTPONED = parse_message_name("syscall.postponed")
SYSCALL_SUCCEEDED = parse_message_name("syscall.succeeded")
SYSCALL_FAILED = parse_message_name("syscall.failed")
SYSCALL_OUTCOME_UNKNOWN = parse_message_name("syscall.outcome_unknown")
SYSCALL_TIMED_OUT = parse_message_name("syscall.timed_out")
SYSCALL_CANCELLED = parse_message_name("syscall.cancelled")


class SyscallRequested(BaseModel):
    """One requested syscall with its compact Step prompt and shared front.

    Decision requests carry a compact prompt and an optional new definition.
    Other syscall requests carry neither.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    context_id: ContextId
    run_id: RunId | None
    origin: OperationOrigin
    request: SyscallRequest
    deadline_at: OccurredAt | None
    host_handle_source_operation_id: OperationId | None
    host_admission: NativeOperationAdmission | None = None
    host_source_operation_id: OperationId | None = None
    prompt: StepPromptRecord | None = None
    definition: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="syscall.prompt-definition"),
    ] = None
    delivery: OutboundDelivery | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("run_id")
    @classmethod
    def _validate_run_id(cls, value: RunId | None) -> RunId | None:
        return None if value is None else require_run_id(value)

    @model_validator(mode="after")
    def _validate_owner(self):
        validate_operation_run_owner(self.origin, self.run_id)
        validate_native_source(
            self.request.name,
            self.host_admission,
            self.host_source_operation_id,
            self.operation_id,
            handle_source_operation_id=self.host_handle_source_operation_id,
            context_id=self.context_id,
            run_id=self.run_id,
            origin=self.origin,
        )
        return self


class SettledHandleReadiness(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: HandlePublicIdentity
    context_id: ContextId
    owner_run_id: RunId
    operation: str = Field(min_length=1)
    content_authority: MessageAuthority


class SyscallSucceeded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    result: SyscallResult
    shell_execution: ShellExecutionInterval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    handle_ready: SettledHandleReadiness | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    value_ref: ResultValueRef | None = Field(
        default=None, exclude_if=lambda ref: ref is None
    )
    # The external sources the operation read, each with the version it read.
    sources: tuple[SourceRead, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


class SyscallExecutionStarted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    # The calling code gets a Handle and this work goes on after it, until this
    # deadline. Any other call ends with its reply.
    returned_handle: bool = Field(default=False, exclude_if=lambda value: not value)
    deadline_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SyscallQueued(BaseModel):
    """The calling code gets a Handle of work that has not left yet.

    The phase stays REQUEST_COMMITTED: a Host that stops now sent nothing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    deadline_at: OccurredAt | None


class SyscallPostponed(BaseModel):
    """An outbound send certainly did not arrive and is tried again later."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    error: DeliveryError
    next_attempt_at: OccurredAt


class SyscallAuthorizationNoted(BaseModel):
    """Pre-effect authorization evidence. The phase stays REQUEST_COMMITTED."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    authorization: OperationAuthorization


class SyscallSettledInError(BaseModel):
    """The payload every non-success terminal Syscall Message carries.

    Which failure it was is carried by the Message name alone, so the four
    names share one closed payload shape instead of four identical ones.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    error: SyscallError
    shell_execution: ShellExecutionInterval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    handle_ready: SettledHandleReadiness | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


SETTLEMENT_OUTCOME_BY_MESSAGE: Mapping[MessageName, OperationOutcome] = {
    SYSCALL_FAILED: OperationOutcome.FAILED,
    SYSCALL_OUTCOME_UNKNOWN: OperationOutcome.OUTCOME_UNKNOWN,
    SYSCALL_TIMED_OUT: OperationOutcome.TIMED_OUT,
    SYSCALL_CANCELLED: OperationOutcome.CANCELLED,
}

MESSAGE_BY_SETTLEMENT_OUTCOME: Mapping[OperationOutcome, MessageName] = {
    outcome: name for name, outcome in SETTLEMENT_OUTCOME_BY_MESSAGE.items()
}

# Every Message that ends a recorded call.
CALL_END_MESSAGE_NAMES: frozenset[MessageName] = frozenset(
    (SYSCALL_SUCCEEDED, *SETTLEMENT_OUTCOME_BY_MESSAGE)
)

if frozenset(SETTLEMENT_OUTCOME_BY_MESSAGE.values()) | {
    OperationOutcome.SUCCEEDED
} != frozenset(OperationOutcome):
    raise ValueError(
        "kernel.syscall.messages: every OperationOutcome that carries an error "
        "must have exactly one canonical Message name; "
        f"mapped={sorted(outcome.value for outcome in SETTLEMENT_OUTCOME_BY_MESSAGE.values())!r} "
        f"declared={sorted(outcome.value for outcome in OperationOutcome)!r}"
    )


SYSCALL_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (SYSCALL_REQUESTED, SyscallRequested),
    (SYSCALL_AUTHORIZATION_NOTED, SyscallAuthorizationNoted),
    (SYSCALL_QUEUED, SyscallQueued),
    (SYSCALL_EXECUTION_STARTED, SyscallExecutionStarted),
    (SYSCALL_POSTPONED, SyscallPostponed),
    (SYSCALL_SUCCEEDED, SyscallSucceeded),
    *((name, SyscallSettledInError) for name in SETTLEMENT_OUTCOME_BY_MESSAGE),
)


def reduce_syscall_message(state: BaseModel, message: Message) -> NativeOperationState:
    current = require_closed_frozen_model_instance(
        state,
        model_type=NativeOperationState,
        location="syscall.messages.reduce_syscall_message.state",
    )
    if message.meta.name == SYSCALL_REQUESTED:
        payload = _payload(message, SyscallRequested)
        if current.get(payload.operation_id) is not None:
            raise ValueError(
                "syscall reducer divergence: duplicate request; "
                f"operation_id={payload.operation_id!r} "
                f"message_id={message.meta.id!r}"
            )
        _require_derived_decision_id(payload, message)
        record = NativeOperationRecord(
            operation_id=payload.operation_id,
            context_id=payload.context_id,
            run_id=payload.run_id,
            origin=payload.origin,
            request=payload.request,
            request_message_id=message.meta.id,
            requested_at=message.meta.at,
            deadline_at=payload.deadline_at,
            host_admission=payload.host_admission,
            host_source_operation_id=payload.host_source_operation_id,
            host_handle_source_operation_id=payload.host_handle_source_operation_id,
            phase=OperationPhase.REQUEST_COMMITTED,
            delivery=payload.delivery,
        )
        return current.append(record)
    if message.meta.name == SYSCALL_AUTHORIZATION_NOTED:
        noted = _payload(message, SyscallAuthorizationNoted)
        existing = current.require(noted.operation_id)
        if existing.phase is not OperationPhase.REQUEST_COMMITTED:
            raise ValueError(
                "syscall reducer divergence: authorization is pre-effect evidence; "
                f"operation_id={noted.operation_id!r} phase={existing.phase.value!r} "
                f"message_id={message.meta.id!r}"
            )
        if existing.authorization == noted.authorization:
            return current
        if not _authorization_follows(existing.authorization, noted.authorization):
            raise ValueError(
                "syscall reducer divergence: authorization note conflicts; "
                f"operation_id={noted.operation_id!r} "
                f"message_id={message.meta.id!r}"
            )
        return current.replace(
            existing.model_copy(update={"authorization": noted.authorization})
        )
    if message.meta.name == SYSCALL_QUEUED:
        queued = _payload(message, SyscallQueued)
        waiting = current.require(queued.operation_id)
        if waiting.phase is not OperationPhase.REQUEST_COMMITTED:
            raise ValueError("Only a call that has not started can be queued")
        return current.replace(
            waiting.model_copy(
                update={"returned_handle": True, "deadline_at": queued.deadline_at}
            )
        )
    if message.meta.name == SYSCALL_EXECUTION_STARTED:
        started = _payload(message, SyscallExecutionStarted)
        executing = transition_operation(
            current.require(started.operation_id),
            OperationPhase.EXECUTING,
        )
        if started.returned_handle:
            executing = executing.model_copy(
                update={"returned_handle": True, "deadline_at": started.deadline_at}
            )
        return current.replace(
            _with_delivery(
                executing,
                lambda delivery: {
                    "attempts": delivery.attempts + 1,
                    "next_attempt_at": None,
                },
            )
        )
    if message.meta.name == SYSCALL_POSTPONED:
        postponed = _payload(message, SyscallPostponed)
        return current.replace(
            _with_delivery(
                transition_operation(
                    current.require(postponed.operation_id),
                    OperationPhase.REQUEST_COMMITTED,
                ),
                lambda _: {
                    "next_attempt_at": postponed.next_attempt_at,
                    "last_error": postponed.error,
                },
            )
        )
    if message.meta.name == SYSCALL_SUCCEEDED:
        succeeded = _payload(message, SyscallSucceeded)
        return _reduce_settlement(
            current,
            message,
            succeeded.operation_id,
            outcome=OperationOutcome.SUCCEEDED,
            result=succeeded.result,
            error=None,
            shell_execution=succeeded.shell_execution,
            value_ref=succeeded.value_ref,
            sources=succeeded.sources,
        )
    settlement_outcome = SETTLEMENT_OUTCOME_BY_MESSAGE.get(message.meta.name)
    if settlement_outcome is not None:
        settled = _payload(message, SyscallSettledInError)
        return _reduce_settlement(
            current,
            message,
            settled.operation_id,
            outcome=settlement_outcome,
            result=None,
            error=settled.error,
            shell_execution=settled.shell_execution,
        )
    raise ValueError(
        "syscall.messages.reduce_syscall_message: unexpected Message; "
        f"message_id={message.meta.id!r} name={message.meta.name!r}"
    )


def _with_delivery[Record: OperationRecord](
    operation: Record,
    changes: Callable[[OutboundDelivery], dict[str, object]],
) -> Record:
    if not isinstance(operation, NativeOperationRecord) or operation.delivery is None:
        return operation
    delivery = operation.delivery
    return operation.model_copy(
        update={"delivery": delivery.model_copy(update=changes(delivery))}
    )


def requested_prompt_definition(
    message: Message,
) -> RetainedDefinitionSegment | None:
    """The static front one request Message carries, or None."""

    if message.meta.name != SYSCALL_REQUESTED:
        return None
    payload = _payload(message, SyscallRequested)
    if payload.definition is None:
        return None
    return RetainedDefinitionSegment.model_validate(payload.definition)


def requested_step_prompt(message: Message) -> StepPromptRecord | None:
    """The prompt projection one request Message carries, or None.

    The Job aggregate reducer's own read: every other Message name, and every
    request that is not a Step's decision, carries none.
    """

    if message.meta.name != SYSCALL_REQUESTED:
        return None
    return _payload(message, SyscallRequested).prompt


def _reduce_settlement(
    state: NativeOperationState,
    message: Message,
    operation_id: OperationId,
    *,
    outcome: OperationOutcome,
    result: SyscallResult | None,
    error: SyscallError | None,
    shell_execution: ShellExecutionInterval | None,
    value_ref: ResultValueRef | None = None,
    sources: tuple[SourceRead, ...] = (),
) -> NativeOperationState:
    existing = state.get(operation_id)
    if existing is None:
        raise ValueError(
            "syscall reducer divergence: settlement has no prior request; "
            f"operation_id={operation_id!r} message_id={message.meta.id!r}"
        )
    if message.meta.caused_by != existing.request_message_id:
        raise ValueError(
            "syscall reducer divergence: settlement caused_by must equal its "
            "same-log request MessageId; "
            f"operation_id={operation_id!r} "
            f"expected={existing.request_message_id!r} "
            f"actual={message.meta.caused_by!r}"
        )
    settled = transition_operation(
        existing,
        OperationPhase.SETTLED,
        message_id=message.meta.id,
        occurred_at=message.meta.at,
        outcome=outcome,
        result=result,
        error=error,
    )
    if shell_execution is not None:
        if (
            existing.request.name != "shell.invocation"
            or existing.phase is not OperationPhase.EXECUTING
        ):
            raise ValueError("Shell execution timing requires a started invocation")
        settled = settled.model_copy(update={"shell_execution": shell_execution})
    if value_ref is not None:
        settled = settled.model_copy(update={"value_ref": value_ref})
    if sources:
        settled = settled.model_copy(update={"sources": sources})
    return state.replace(settled)


def _require_derived_decision_id(
    payload: SyscallRequested,
    message: Message,
) -> None:
    """Refuse a Step inference that is not the Step's own decision operation.

    A Step holds at most one decision, and every reader finds it by the id
    derived from the Step and the decision ordinal. Deciding that here, where
    the operation is requested, is what makes the derived id the whole answer:
    a second inference for the same Step can never be committed, so no reader
    has to re-check the rule over the Step's operations.
    """

    if payload.request.name != MODEL_INFER_SYSCALL:
        return
    origin = payload.origin
    if not isinstance(origin, StepOperationOrigin):
        return
    expected = OperationId(
        derive_operation_id(
            step_id=str(origin.step_id),
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )
    if payload.operation_id != expected:
        raise ValueError(
            "syscall reducer divergence: a Step inference must carry the "
            "decision OperationId derived from its Step; "
            f"step_id={origin.step_id!r} "
            f"operation_id={payload.operation_id!r} expected={expected!r} "
            f"message_id={message.meta.id!r}"
        )


def _authorization_follows(
    current: OperationAuthorization | None,
    noted: OperationAuthorization,
) -> bool:
    """The same card may be granted. A later card may wait again before the effect.

    The phase is already ``REQUEST_COMMITTED``. A grant is not reopened onto
    the same card, and a different goal cannot replace the recorded wait.
    """

    if current is None:
        return True
    if current.goal_epoch != noted.goal_epoch:
        return False
    same_cards = current.request_message_ids == noted.request_message_ids
    if (
        current.state is OperationAuthorizationState.AWAITING
        and noted.state is OperationAuthorizationState.GRANTED
    ):
        return same_cards
    return (
        noted.state is OperationAuthorizationState.AWAITING
        and not same_cards
        and current.state
        in {OperationAuthorizationState.AWAITING, OperationAuthorizationState.GRANTED}
    )


def _payload[PayloadT: BaseModel](
    message: Message,
    model_type: type[PayloadT],
) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=model_type,
        location=(
            "syscall.messages.reduce_syscall_message.data "
            f"message_id={message.meta.id!r}"
        ),
    )


__all__ = [
    "CALL_END_MESSAGE_NAMES",
    "MESSAGE_BY_SETTLEMENT_OUTCOME",
    "SYSCALL_AUTHORIZATION_NOTED",
    "SYSCALL_CANCELLED",
    "SYSCALL_EXECUTION_STARTED",
    "SYSCALL_FAILED",
    "SYSCALL_OUTCOME_UNKNOWN",
    "SYSCALL_PAYLOADS",
    "SYSCALL_POSTPONED",
    "SYSCALL_QUEUED",
    "SYSCALL_REQUESTED",
    "SYSCALL_SUCCEEDED",
    "SYSCALL_TIMED_OUT",
    "SyscallAuthorizationNoted",
    "SyscallExecutionStarted",
    "SyscallPostponed",
    "SyscallQueued",
    "SyscallRequested",
    "SyscallSettledInError",
    "SyscallSucceeded",
    "reduce_syscall_message",
    "requested_prompt_definition",
    "requested_step_prompt",
]
