"""Frozen WorkItem and relation contracts owned by one Job."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.resource_attachment import SubmittedResource
from perdura.kernel.context.change import ContextChanged
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.publications import PublicationFile, ResultPublication
from perdura.kernel.context.work.records import (
    WorkCancellationReason,
    WorkDelegation,
    WorkItemDefinition,
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkReturn,
    WorkState,
    WorkWait,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class WorkExecutionTrace(BaseModel):
    """Explicit execution provenance; operator writes carry neither identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: RunId | None = None
    step_id: StepId | None = None

    @model_validator(mode="after")
    def _require_whole_trace(self) -> WorkExecutionTrace:
        if (self.run_id is None) != (self.step_id is None):
            raise ValueError("Work execution provenance requires both Run and Step")
        return self


class CreateWorkItem(WorkExecutionTrace):
    """Request one WorkItem, stating which producer is asking for it.

    `origin` carries no default for the same reason `WorkItemDefinition.origin`
    carries none: a third producer must state what it is rather
    than silently inherit `AGENT`. It also decides whether the
    observation-ref rule applies, so a defaulted value would be a rule
    exemption chosen by omission.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    context_id: ContextId
    goal: str = Field(min_length=1)
    done_when: tuple[str, ...] | None = None
    initial_refs: tuple[MessageId, ...]
    origin: WorkItemOrigin
    delegation: WorkDelegation | None = None
    message_id: MessageId
    occurred_at: OccurredAt

    @field_validator("done_when")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)


class StartWorkItem(WorkExecutionTrace):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    message_id: MessageId
    occurred_at: OccurredAt


class UpdateWorkItem(WorkExecutionTrace):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    goal: str | None = None
    done_when: tuple[str, ...] | None = None
    waiting_for: WorkWait | None = None
    progress: str | None = Field(default=None, max_length=400)
    message_id: MessageId
    occurred_at: OccurredAt

    @field_validator("done_when")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)

    @model_validator(mode="after")
    def _validate_update(self) -> UpdateWorkItem:
        if (
            self.goal is None
            and self.done_when is None
            and self.waiting_for is None
            and self.progress is None
        ):
            raise ValueError("WorkItem update requires a changed field")
        if self.goal is not None and not self.goal.strip():
            raise ValueError("WorkItem update goal must not be blank")
        return self


class WorkResultInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    title: str = Field(min_length=1)
    resources: tuple[SubmittedResource, ...] = Field(min_length=1)


class WorkResultVersion(WorkResultInput):
    version: int = Field(ge=1)
    goal: str
    done_when: tuple[str, ...] | None


class CompleteWorkItem(WorkExecutionTrace):
    """Complete an active commitment and atomically record its optional result."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    result: WorkResultInput | None = None
    files: tuple[PublicationFile, ...] = ()
    title: str | None = None
    returned: WorkReturn | None = None
    # The source versions the result rests on, compared before it committed.
    sources: tuple[SourceRead, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    message_id: MessageId
    occurred_at: OccurredAt


class CancelWorkItem(WorkExecutionTrace):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    reason: WorkCancellationReason
    # How the work ended, orthogonal to `reason` (who cancelled). Defaulted so
    # a caller that states nothing means exactly what a cancel has always
    # meant; the Agent's own account of a failed attempt is required by
    # `decide_cancel_work_item` and bounded by WORK_CANCELLATION_NOTE_CHARS
    # there, never by a field constraint here.
    result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED
    note: str | None = None
    message_id: MessageId
    occurred_at: OccurredAt


class WorkCreated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item: WorkItemDefinition
    initial_refs: tuple[MessageId, ...]
    context_change: ContextChanged | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkStarted(WorkExecutionTrace):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    context_change: ContextChanged | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkUpdated(WorkExecutionTrace):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    goal: str | None = None
    done_when: tuple[str, ...] | None = None
    waiting_for: WorkWait | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    progress: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("done_when")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)


class WorkCompleted(WorkExecutionTrace):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    result: WorkResultVersion | None = None
    publication: ResultPublication | None = None
    returned: WorkReturn | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sources: tuple[SourceRead, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    context_change: ContextChanged | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkCancelled(WorkExecutionTrace):
    """The one durable record of a cancel's outcome.

    ``result`` and ``note`` are declared optional with defaults so an
    already-persisted version-1 row -- which carries neither -- decodes to
    ``ABANDONED``/``None``, the meaning that row has always had. This is the
    same permanent, never-backfilled compatibility gap ``WorkPhase``'s
    ``WAITING`` alias and ``WorkItemRecord.origin`` already accept: the
    registered definition stays at version 1 with no migration chain, because
    a name has exactly one definition and, without a chain, exactly one
    accepted version.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    reason: WorkCancellationReason
    result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED
    note: str | None = None


__all__ = [
    "CancelWorkItem",
    "CompleteWorkItem",
    "CreateWorkItem",
    "StartWorkItem",
    "UpdateWorkItem",
    "WorkCancellationReason",
    "WorkCancelled",
    "WorkCompleted",
    "WorkCreated",
    "WorkItemDefinition",
    "WorkItemOrigin",
    "WorkItemRecord",
    "WorkPhase",
    "WorkRef",
    "WorkStarted",
    "WorkState",
    "WorkUpdated",
    "WorkWait",
]
