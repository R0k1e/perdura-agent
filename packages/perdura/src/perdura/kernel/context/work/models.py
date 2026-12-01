"""Frozen WorkItem, relation, and wait contracts owned by one Job."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
)
from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.json import validate_json_object_projection
from perdura.abi.notice.message import (
    ExternalProtocolData,
    MessageMeta,
)
from perdura.abi.resource_attachment import SubmittedResource
from perdura.kernel.context.change import ContextChanged
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.publications import PublicationFile, ResultPublication
from perdura.kernel.context.work.records import (
    WorkCancellationReason,
    WorkItemDefinition,
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageWorkWait,
    OperationWorkWait,
    WorkWait,
    WorkWaitWakeReason,
    wait_message_is_eligible,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    ScheduleId,
    StepId,
    WorkItemId,
)
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

CanonicalWorkMessageData = Annotated[
    JsonValue,
    BeforeValidator(
        lambda value: validate_json_object_projection(
            value,
            location="CanonicalWorkMessageData",
        )
    ),
    ExternalProtocolData(protocol="canonical-work-message-payload"),
]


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
    message_id: MessageId
    occurred_at: OccurredAt

    @field_validator("done_when")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)

    @model_validator(mode="after")
    def _validate_update(self) -> UpdateWorkItem:
        if self.goal is None and self.done_when is None:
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
    deadline_cancel_message_id: MessageId | None = None


class RegisterWorkWait(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: RunId
    work_item_id: WorkItemId
    # The awaited Handle identities live on the wait's own matches, one beside
    # each match that names one, so this command carries no second copy of them.
    # A DeadlineWorkWait names
    # no Handle because it holds no match to name one on, which is what used to
    # need a validator here.
    wait: WorkWait
    deadline_schedule_id: ScheduleId | None = None
    message_id: MessageId
    occurred_at: OccurredAt
    schedule_message_id: MessageId | None = None

    @model_validator(mode="after")
    def _validate_deadline_schedule(self) -> RegisterWorkWait:
        requires_schedule = isinstance(self.wait, DeadlineWorkWait) or (
            isinstance(self.wait, (MessageWorkWait, OperationWorkWait))
            and self.wait.deadline_at is not None
        )
        has_schedule_id = self.deadline_schedule_id is not None
        has_schedule_message_id = self.schedule_message_id is not None
        if has_schedule_id != has_schedule_message_id:
            raise ValueError(
                "RegisterWorkWait deadline schedule identity requires both "
                "deadline_schedule_id and schedule_message_id"
            )
        has_schedule_identity = has_schedule_id and has_schedule_message_id
        if requires_schedule != has_schedule_identity:
            raise ValueError(
                "RegisterWorkWait deadline_schedule_id is required exactly for "
                "a DEADLINE wait or a MESSAGE/OPERATION wait carrying deadline_at"
            )
        return self


class WorkResolutionMessage(BaseModel):
    """Closed canonical Message metadata required by deterministic wait matching."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    meta: MessageMeta
    data: CanonicalWorkMessageData


class WithdrawWorkWait(BaseModel):
    """Command: retract a WorkItem's own registered wait.

    Carries no resolution Message and no awaited identity, because withdrawal
    asserts nothing about the world -- it discards the registration the Agent
    itself made. That is the whole difference from ``ResolveWorkWait``, whose
    settled matching Message is the evidence that the awaited thing happened.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    message_id: MessageId
    occurred_at: OccurredAt
    deadline_cancel_message_id: MessageId | None = None


class WorkWaitResolutionEntry(BaseModel):
    """One match's satisfying Message, with the position that proves its order.

    The Message and its position travel together because every check this
    command makes is about the pair: identity has to agree with the carried
    Message, and position has to follow the registration unless the message
    is a reply an identity match names.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    resolution_id: MessageId
    resolution_message: WorkResolutionMessage
    resolution_position: LogPosition

    @model_validator(mode="after")
    def _validate_identity(self) -> WorkWaitResolutionEntry:
        if self.resolution_message.meta.id != self.resolution_id:
            raise ValueError(
                "WorkWaitResolutionEntry.resolution_message identity mismatch; "
                f"resolution_id={self.resolution_id!r} "
                f"message_id={self.resolution_message.meta.id!r}"
            )
        return self


class ResolveWorkWait(BaseModel):
    """Command: resolve one registered wait with its whole satisfying assignment.

    ``resolutions`` is one entry per match, in the wait's match-declaration
    order. A wait over one Message is the length-1 case.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    resolutions: tuple[WorkWaitResolutionEntry, ...] = Field(min_length=1)
    registration_position: LogPosition
    message_id: MessageId
    occurred_at: OccurredAt
    deadline_cancel_message_id: MessageId | None = None

    @property
    def resolution_ids(self) -> tuple[MessageId, ...]:
        return tuple(entry.resolution_id for entry in self.resolutions)

    @model_validator(mode="after")
    def _validate_resolutions(self) -> ResolveWorkWait:
        for entry in self.resolutions:
            if not wait_message_is_eligible(
                entry.resolution_message,
                position=entry.resolution_position,
                registration_position=self.registration_position,
            ):
                raise ValueError(
                    "ResolveWorkWait resolution must follow registration unless "
                    "it is an addressed reply or Handle readiness; "
                    f"registration_position={self.registration_position!r} "
                    f"resolution_position={entry.resolution_position!r}"
                )
        identities = self.resolution_ids
        if len(frozenset(identities)) != len(identities):
            raise ValueError(
                "ResolveWorkWait: each match is satisfied by its own Message, so "
                f"one Message cannot appear twice; resolution_ids={identities!r}"
            )
        return self


class FireWorkDeadline(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    schedule_id: ScheduleId
    schedule_message_id: MessageId
    work_message_id: MessageId
    fired_at: OccurredAt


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

    @field_validator("done_when")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)


class WorkCompleted(WorkExecutionTrace):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    result: WorkResultVersion | None = None
    publication: ResultPublication | None = None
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


class WorkWaitRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: RunId
    work_item_id: WorkItemId
    wait: WorkWait


class WorkWaitWithdrawn(BaseModel):
    """Fact: a WorkItem retracted its own registered wait.

    Distinguishable in the log from ``WorkWaitResolved`` on purpose: a reader
    can tell a wait that matched from one its owner stopped waiting on, which
    was not expressible while leaving an unmatched wait required cancelling
    the WorkItem.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId


class WorkWaitResolved(BaseModel):
    """Fact: one registered wait reached its terminal satisfaction condition.

    For a Message wait, ``resolution_ids`` names the whole satisfying
    assignment in the wait's match-declaration order. For an Operation wait it
    names the terminal Operation messages in the registered OperationId order.
    In either case a reader can answer why the wait settled without recovering
    an order from a matching expression or a future-only notification.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    resolution_ids: tuple[MessageId, ...] = Field(min_length=1)
    # Closed wake reason the mailbox item states. Optional so facts recorded
    # before this field existed still decode; new facts always set it.
    wake_reason: WorkWaitWakeReason | None = None


class WorkWaitDeadlineNoticed(BaseModel):
    """Fact: a MessageWorkWait's deadline fired before its match resolved.

    Purely a Task-wake notice: unlike
    ``WorkWaitResolved``, committing this fact never touches
    ``WorkItemRecord.active_wait`` -- the registration named by
    ``registration_id`` remains exactly as it was, still able to resolve
    normally against a later-arriving message.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId


__all__ = [
    "CancelWorkItem",
    "CanonicalWorkMessageData",
    "CompleteWorkItem",
    "CreateWorkItem",
    "DeadlineWorkWait",
    "FireWorkDeadline",
    "MessageWorkWait",
    "OperationWorkWait",
    "RegisterWorkWait",
    "ResolveWorkWait",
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
    "WorkWaitDeadlineNoticed",
    "WorkWaitRegistered",
    "WorkWaitRegistration",
    "WorkWaitResolutionEntry",
    "WorkWaitResolved",
    "WorkWaitWakeReason",
]
