"""Native operation facts and their explicit public projection."""

from typing import Self

from perdura.abi.execution.native_admission import NativeOperationAdmission
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    MessageOperationOrigin,
    OperationAuthorizationState,
    OperationOrigin,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    OperationRecord,
    RecordedSyscallSuccess,
    StepOperationOrigin,
    SyscallName,
    operation_outcome_certainty,
    recorded_failure_outcome,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.execution.web_transfer_admission import (
    WebTransferAdmission,
    WebTransferKind,
)
from perdura.abi.json import JsonValue
from perdura.abi.tool.results import ShellExecutionInterval
from perdura.kernel.delivery.models import OutboundDelivery
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .result_storage import ResultValueRef


class NativeOperationRecord(OperationRecord):
    # Only native WorkItem waits need the exact owner-local request position.
    request_position: LogPosition | None = Field(
        default=None, exclude_if=lambda position: position is None
    )
    host_handle_source_operation_id: OperationId | None
    host_admission: NativeOperationAdmission | None = None
    host_source_operation_id: OperationId | None = None
    # The calling code holds a Handle to this Operation, whose work goes on.
    returned_handle: bool = Field(default=False, exclude_if=lambda value: not value)
    # The limit stated for the work. `deadline_at` counts it from where the work
    # started, so the time from the request to it also holds the wait before.
    limit_seconds: float | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # When the call last left for its effect. Its end does not say whether it had.
    started_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    shell_execution: ShellExecutionInterval | None = None
    value_ref: ResultValueRef | None = Field(
        default=None, exclude_if=lambda ref: ref is None
    )
    # The external sources this operation read, each with the version it read.
    sources: tuple[SourceRead, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # The recipient and the attempts of an outbound send.
    delivery: OutboundDelivery | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _require_native_source(self) -> Self:
        if (self.delivery is None) is isinstance(self.origin, MessageOperationOrigin):
            raise ValueError("An outbound send names its Message and its recipient")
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

    @property
    def outlives_its_code(self) -> bool:
        """Whether a Handle stands for this work, which goes on without its code."""

        return self.returned_handle or self.host_handle_source_operation_id is not None

    @property
    def works_on(self) -> bool:
        """Whether this work is still to end and records its end without its code."""

        return self.outcome is None and (
            self.returned_handle
            or (
                self.host_handle_source_operation_id is not None
                and self.phase is OperationPhase.EXECUTING
            )
        )

    @property
    def waits_for_approval(self) -> bool:
        """Whether a person has still to decide before this call may begin.

        Work in a queue is admitted again when it leaves, so it can wait here
        after its Handle was given.
        """

        return (
            self.phase is OperationPhase.REQUEST_COMMITTED
            and self.authorization is not None
            and self.authorization.state is OperationAuthorizationState.AWAITING
        )

    @property
    def certainty(self) -> OperationOutcomeCertainty:
        return (
            OperationOutcomeCertainty.RUNNING
            if self.works_on and not self.waits_for_approval
            else operation_outcome_certainty(
                self.phase, self.outcome, started=self.started_at is not None
            )
        )

    def public_record(self) -> OperationRecord:
        """Project Agent-visible operation data without Host source facts."""
        return OperationRecord.model_validate(
            self.model_dump(
                exclude={
                    "host_admission",
                    "host_source_operation_id",
                    "host_handle_source_operation_id",
                    "returned_handle",
                    "limit_seconds",
                    "started_at",
                    "shell_execution",
                    "value_ref",
                    "sources",
                    "delivery",
                    "request_position",
                }
            )
        )


def validate_native_source(
    name: SyscallName,
    admission: NativeOperationAdmission | None,
    source_operation_id: OperationId | None,
    operation_id: OperationId,
    *,
    handle_source_operation_id: OperationId | None,
    context_id: ContextId,
    run_id: RunId | None,
    origin: OperationOrigin,
) -> None:
    """Keep native source linkage inseparable from its closed admission facts."""
    if handle_source_operation_id is not None:
        if handle_source_operation_id == operation_id or (
            run_id is None and not isinstance(origin, CodeRunOperationOrigin)
        ):
            raise ValueError(
                "Host Handle requires a distinct invoking execution operation"
            )
    if (admission is None) != (source_operation_id is None):
        raise ValueError("Native admission requires its exact invoking operation")
    if admission is not None:
        expected = (
            (
                "web.download"
                if admission.transfer_kind is WebTransferKind.DOWNLOAD
                else "web.request"
            )
            if isinstance(admission, WebTransferAdmission)
            else "web.search"
        )
        if name != SyscallName(expected) or source_operation_id == operation_id:
            raise ValueError("Native admission requires a distinct matching source")
        if (
            isinstance(admission, WebTransferAdmission)
            and source_operation_id != admission.source_operation_id
        ):
            raise ValueError(
                "Web transfer admission source linkage must match its native record"
            )
        if isinstance(admission, WebTransferAdmission):
            if admission.code_run_claim_id is not None:
                matches = (
                    run_id is None
                    and handle_source_operation_id == source_operation_id
                    and isinstance(origin, CodeRunOperationOrigin)
                    and admission.code_run_claim_id == origin.claim_message_id
                )
            else:
                matches = (
                    admission.run_id == run_id
                    and isinstance(origin, StepOperationOrigin)
                    and admission.step_id == origin.step_id
                )
            if not matches or admission.context_id != context_id:
                raise ValueError(
                    "Web transfer admission differs from its native Context or execution"
                )


# Retired v0.1.4 Step suspension syscall; it paused execution rather than
# running an Agent tool call.
RETIRED_ARCHIVED_CONTROL_SYSCALLS = frozenset({"run.suspend"})


def is_archived_tool_operation(row: NativeOperationRecord) -> bool:
    """Whether an Operation on a released CodeRun is an Agent tool call."""

    return (
        row.request.tool_name is not None
        and row.request.name not in RETIRED_ARCHIVED_CONTROL_SYSCALLS
    )


class OperationFigures(BaseModel):
    """What a sum over the calls of code needs of each one, kept beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId
    name: str
    invocation_key: str | None = None
    # A Tool's own record of how a call went, beside what the call did.
    reports_outcome: bool = False
    # False for internal syscalls or retired controls on released Steps.
    archived_tool: bool = True
    requested_at: OccurredAt
    terminal_at: OccurredAt | None = None
    outcome: OperationOutcome | None = None


def operation_figures(row: NativeOperationRecord) -> str | None:
    """The figures of a call of code; no other Operation has any."""

    if not isinstance(row.origin, CodeRunOperationOrigin):
        return None
    return OperationFigures(
        claim_id=row.origin.claim_message_id,
        name=str(row.request.tool_name or row.request.name),
        invocation_key=row.request.invocation_key,
        reports_outcome=row.request.name == TOOL_OUTCOME_SYSCALL,
        archived_tool=is_archived_tool_operation(row),
        requested_at=row.requested_at,
        terminal_at=row.terminal_at,
        outcome=row.outcome,
    ).model_dump_json(exclude_defaults=True)


def project_operation_result(record: OperationRecord) -> JsonValue:
    if record.outcome is None:
        return None
    if record.result is not None:
        return RecordedSyscallSuccess(result=record.result).model_dump(mode="json")
    if record.error is None:
        raise RuntimeError("Settled operation has no terminal payload")
    return recorded_failure_outcome(record.outcome, record.error).model_dump(
        mode="json"
    )
