"""Public immutable Event subscription and activity read contracts."""

import math
from typing import Annotated, Literal, Self

from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.events import (
    EventActivityKind,
    EventExecutionKind,
    EventFunctionAction,
    EventSourceKind,
    EventSourceRuntimeStatus,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileEventSource,
    FileEventValue,
    MessageEventSource,
    MessageEventValue,
    SubscriptionHoldReason,
    SubscriptionId,
    SubscriptionName,
    TimerEventSource,
    TimerEventValue,
    WebhookEventValue,
    WorkItemEventSource,
    WorkItemEventValue,
)
from perdura.contracts.messaging.channels import UnreadableRecord
from perdura.primitive.identities import ContextId, MessageId
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator


class WebhookEventSourceView(BaseModel, frozen=True):
    """Public webhook source view carrying the URL its calls arrive on.

    ``ingress_url`` is derived per read from the instance's published base URL
    and the registered ingress route; it is never persisted, because a stored
    copy would outlive both.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventSourceKind.WEBHOOK] = EventSourceKind.WEBHOOK
    endpoint_id: str
    condition: CelCondition | None = None
    ingress_url: str


EventSourceSpecView = (
    Annotated[TimerEventSource, Field(discriminator="schedule")]
    | WebhookEventSourceView
    | FileEventSource
    | WorkItemEventSource
    | MessageEventSource
)
EventSourceValueView = Annotated[
    TimerEventValue
    | FileEventValue
    | WebhookEventValue
    | WorkItemEventValue
    | MessageEventValue,
    Field(discriminator="kind"),
]


class EventWakeExecutionView(BaseModel, frozen=True):
    """A firing with no action: it wakes its owner's model with the event."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventExecutionKind.WAKE] = EventExecutionKind.WAKE
    owner_context_id: ContextId


class EventCodeExecutionView(BaseModel, frozen=True):
    """A firing that ran its action as a background CodeRun."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventExecutionKind.CODE] = EventExecutionKind.CODE
    phase: OperationPhase | None = None
    error: str | None = None


EventActionExecutionView = Annotated[
    EventWakeExecutionView | EventCodeExecutionView,
    Field(discriminator="kind"),
]


class CommandSummary(BaseModel, frozen=True):
    """The recorded commands of one subscription, including its latest ending."""

    model_config = ConfigDict(extra="forbid")

    attempts: int
    skipped: int
    duration_ms: float | None
    fired_at: float | None
    exit_code: int | None
    status: OperationOutcome | None
    pause_reason: SubscriptionHoldReason | None


class ContextEvent(BaseModel, frozen=True):
    """One retained source-to-action rule with disposable runtime readiness."""

    model_config = ConfigDict(extra="forbid")

    event_id: SubscriptionId
    owner_context_id: ContextId
    origin: EventSubscriptionOrigin
    source: EventSourceSpecView
    action: EventFunctionAction | None = None
    notify: CodeRunNotify = CodeRunNotify.ON_FAILURE
    status: EventSubscriptionStatus
    source_runtime: EventSourceRuntimeStatus
    fire_count: int = Field(ge=0)
    command_summary: CommandSummary | None = None
    registered_at: float
    next_fire_at: float | None = None
    last_fired_at: float | None = None
    name: SubscriptionName = None
    pause_reason: SubscriptionHoldReason | None = None
    # How the run that paused it failed.
    pause_error: str | None = None
    # The stored row of its function, when that does not read; `action` is null.
    unreadable: UnreadableRecord | None = None


class UnreadableContextEvent(BaseModel, frozen=True):
    """A subscription whose own stored row is damaged.

    It fires nothing and cannot be resumed; cancelling it removes it.
    """

    model_config = ConfigDict(extra="forbid")

    event_id: SubscriptionId
    unreadable: UnreadableRecord


class EventScheduleOccurrenceView(BaseModel, frozen=True):
    """One future timer occurrence projected from the current Context schedule."""

    model_config = ConfigDict(extra="forbid")

    event_id: SubscriptionId
    owner_context_id: ContextId
    scheduled_at: float

    @model_validator(mode="after")
    def _require_finite_timestamp(self) -> Self:
        if not math.isfinite(self.scheduled_at):
            raise ValueError(
                "EventScheduleOccurrenceView.scheduled_at must be finite; "
                f"scheduled_at={self.scheduled_at!r}"
            )
        return self


class EventSourceRejectedView(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActivityKind.SOURCE_REJECTED] = EventActivityKind.SOURCE_REJECTED
    activity_id: MessageId
    event_id: SubscriptionId
    occurred_at: float
    occurrence: EventSourceValueView
    rejection: str


class EventFiredView(BaseModel, frozen=True):
    """One fire and, for an action, the outcome of the CodeRun it ran.

    A firing with no action has no outcome: it is input to its owner's model,
    a fact separate from any WorkItem result.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActivityKind.FIRED] = EventActivityKind.FIRED
    activity_id: MessageId
    event_id: SubscriptionId
    occurred_at: float
    occurrence: EventSourceValueView
    execution: EventActionExecutionView
    outcome: OperationOutcome | None = None


class EventUnreadableView(BaseModel, frozen=True):
    """A stored occurrence that does not read, in its place among the others."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActivityKind.UNREADABLE] = EventActivityKind.UNREADABLE
    activity_id: MessageId
    event_id: SubscriptionId | None = None
    unreadable: UnreadableRecord


EventActivityView = Annotated[
    EventSourceRejectedView | EventFiredView | EventUnreadableView,
    Field(discriminator="kind"),
]


class ContextEventListResponse(RootModel[tuple[ContextEvent, ...]]):
    model_config = ConfigDict(frozen=True)


class UnreadableContextEventListResponse(RootModel[tuple[UnreadableContextEvent, ...]]):
    model_config = ConfigDict(frozen=True)


class EventActivityListResponse(RootModel[tuple[EventActivityView, ...]]):
    model_config = ConfigDict(frozen=True)


class EventScheduleListResponse(RootModel[tuple[EventScheduleOccurrenceView, ...]]):
    model_config = ConfigDict(frozen=True)


__all__ = (
    "ContextEvent",
    "ContextEventListResponse",
    "EventActionExecutionView",
    "EventActivityKind",
    "EventActivityListResponse",
    "EventActivityView",
    "EventCodeExecutionView",
    "EventFiredView",
    "EventScheduleListResponse",
    "EventScheduleOccurrenceView",
    "EventSourceRejectedView",
    "EventSourceRuntimeStatus",
    "EventSourceSpecView",
    "EventUnreadableView",
    "EventWakeExecutionView",
    "UnreadableContextEvent",
    "UnreadableContextEventListResponse",
    "WebhookEventSourceView",
)
