"""Persistent WorkItem records and relation state."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.notice.message import ExternalProtocolData
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
)


class WorkPhase(StrEnum):
    # A WorkItem is active from its creation; the upgrade of a released store
    # turns an item it stored as created into an active one.
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {WorkPhase.COMPLETED, WorkPhase.CANCELLED}


class WorkCancellationReason(StrEnum):
    REQUESTED = "requested"
    CONTEXT_CLOSED = "context_closed"
    POLICY = "policy"


# The bound on the Agent's own account of a failed attempt: one number, read
# by the kernel decision that refuses an over-long note and by nothing else.
# Sized to TASK_VALUE_EXCERPT_CHARS (kernel/task/models.py), the bound the
# runtime already puts on a WorkItem goal it renders into a refusal, so an
# account and the goal it is about are held to the same length. The outcome
# vocabulary itself is declared in the ABI
# (perdura.abi.execution.run_owned_operations.WorkCancellationOutcome),
# because the Agent-visible tool surface closes over it too and a plugin may
# not import the kernel.
WORK_CANCELLATION_NOTE_CHARS = 400


class WorkRef(BaseModel):
    """One immutable creation-time Message citation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    channel_id: ChannelId | None = None


class WorkWaitKind(StrEnum):
    """What a WorkItem declares it waits for; each kind ends in its own way."""

    # A message of this Context: it ends when someone else replies to it,
    # which for an interaction request is the answer.
    MESSAGE = "message"
    # An Operation: it ends when its outcome is recorded.
    OPERATION = "operation"
    # Another WorkItem of this Context: it ends when that item is terminal.
    WORK_ITEM = "work_item"


class WorkWait(BaseModel):
    """The one thing a WorkItem's owner declared the item waits for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: WorkWaitKind
    target_id: str = Field(min_length=1)


class WorkParentRef(BaseModel):
    """The delegator's own WorkItem a delegation was made for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId


def _object_or_none(value: JsonValue) -> JsonValue:
    if value is not None and not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


# A JSON object a delegator hands over: the result schema or the inputs.
DelegatedObject = Annotated[
    JsonValue | None,
    ExternalProtocolData(protocol="work.delegation.object"),
    AfterValidator(_object_or_none),
]


class WorkDelegation(BaseModel):
    """Who asked for one WorkItem, under which request, and what it must return.

    Recorded on the receiver's WorkItem in the transaction that receives the
    delegation. ``delegator_context_id`` is absent for work an operator
    delegated through the Public API. ``anchor_message_id`` is the delegator's
    own message the result is posted under (Personal: the person's original
    request). ``request_message_id`` is the delegation message in the
    receiver's store. ``returns`` is a JSON Schema the result is checked
    against at completion; ``inputs`` are values handed to the owner.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation_id: MessageId
    delegator_context_id: ContextId | None = None
    anchor_message_id: MessageId | None = None
    request_message_id: MessageId
    parent: WorkParentRef | None = None
    returns: DelegatedObject = None
    inputs: DelegatedObject = None


class WorkReturn(BaseModel):
    """The JSON value an owner returned when it completed a WorkItem."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: Annotated[JsonValue, ExternalProtocolData(protocol="work.return.value")]


class WorkResultHead(BaseModel):
    """Immutable version metadata; file bytes and full resources stay in history."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    version: int = Field(ge=1)
    message_id: MessageId
    title: str
    completed_at: OccurredAt
    file_count: int = Field(ge=1)
    files: tuple[str, ...]


class WorkClock(BaseModel):
    """When the facts of one WorkItem were committed.

    A time is None when no such fact is stored. Clearing a wait commits no fact
    of the item, so it moves nothing here.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    created_at: OccurredAt | None = None
    updated_at: OccurredAt | None = None
    # When the item last ended; kept when it starts again.
    terminal_at: OccurredAt | None = None
    # Where the last fact stands in the log.
    position: LogPosition = LogPosition(0)
    # When it was created, started, completed and cancelled, in log order.
    events: tuple[OccurredAt, ...] = ()


class WorkItemRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    context_id: ContextId
    created_by_run_id: RunId | None = None
    created_from_step_id: StepId | None = None
    goal: str = Field(min_length=1)
    # Natural-language clauses, never executable source.
    done_when: tuple[str, ...] | None = None
    phase: WorkPhase = WorkPhase.ACTIVE
    refs: tuple[WorkRef, ...] = ()
    results: tuple[WorkResultHead, ...] = ()
    activity_step_ids: tuple[StepId, ...] = ()
    # Defaulted so records written before this field existed still decode.
    # Their true origin was never recorded and is not recoverable; this is a
    # permanent gap for pre-existing history, not a value to back-fill from
    # `goal`.
    origin: WorkItemOrigin = WorkItemOrigin.AGENT
    # How a cancelled WorkItem ended, written by `reduce_work_cancelled` from
    # the `work.cancelled` fact; None while the item is not cancelled. A
    # record cancelled before this field existed decodes with None: its
    # outcome is not back-filled.
    cancellation_outcome: WorkCancellationOutcome | None = None
    # What the owner declared this item waits for; cleared when it ends.
    waiting_for: WorkWait | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The owner's latest progress line, shown to the delegator.
    progress: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # Present on a WorkItem another Agent or an operator delegated.
    delegation: WorkDelegation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The value the latest completion returned, if it returned one.
    returned: WorkReturn | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The source versions the latest result rests on, as its completion named.
    sources: tuple[SourceRead, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # The fact that last ended this item; cleared when it starts again.
    terminal_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    clock: WorkClock = Field(
        default=WorkClock(), exclude_if=lambda value: value == WorkClock()
    )
    # The owner's account of a cancelled item.
    cancellation_note: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("done_when", mode="before")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)


class WorkItemDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    context_id: ContextId
    created_by_run_id: RunId | None = None
    created_from_step_id: StepId | None = None
    goal: str = Field(min_length=1)
    done_when: tuple[str, ...] | None = None
    origin: WorkItemOrigin
    delegation: WorkDelegation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("done_when")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)
