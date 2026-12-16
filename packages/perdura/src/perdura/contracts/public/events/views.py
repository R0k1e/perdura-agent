"""Public immutable Event subscription and activity read contracts."""

import math
from typing import Annotated, Literal, Self

from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.events import (
    CodeActionSpec,
    EventActionKind,
    EventActivityKind,
    EventSourceKind,
    EventSourceRuntimeStatus,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileEventSource,
    FileEventValue,
    MsgActionSpec,
    SpawnHoldReason,
    SubscriptionId,
    SubscriptionName,
    TimerEventSource,
    TimerEventValue,
    WebhookEventValue,
    WorkItemEventSource,
    WorkItemEventValue,
)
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
)
EventSourceValueView = Annotated[
    TimerEventValue | FileEventValue | WebhookEventValue | WorkItemEventValue,
    Field(discriminator="kind"),
]


class EventMsgExecutionView(BaseModel, frozen=True):
    """The Context a message action addresses through canonical input admission."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActionKind.MSG] = EventActionKind.MSG
    owner_context_id: ContextId


class EventCodeExecutionView(BaseModel, frozen=True):
    """The durable Operation this fire started."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActionKind.CODE] = EventActionKind.CODE
    operation_id: str | None = None
    phase: OperationPhase | None = None
    error: str | None = None


class SpawnActionView(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActionKind.SPAWN] = EventActionKind.SPAWN


class EventSpawnExecutionView(BaseModel, frozen=True):
    """The command a spawn fire ran.

    ``exit_code`` is the command's exit status once it ran to an end, and
    ``stderr_line`` the first non-empty line it wrote to standard error.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActionKind.SPAWN] = EventActionKind.SPAWN
    selected: bool
    operation_id: str | None = None
    phase: OperationPhase | None = None
    error: str | None = None
    exit_code: int | None = None
    stderr_line: str | None = None


EventActionExecutionView = Annotated[
    EventMsgExecutionView | EventCodeExecutionView | EventSpawnExecutionView,
    Field(discriminator="kind"),
]


class EventLastRunView(BaseModel, frozen=True):
    """The latest run a spawn subscription started.

    ``outcome`` is absent while the run has not ended; ``exit_code`` is the
    command's exit status when it ran to an end.
    """

    model_config = ConfigDict(extra="forbid")

    fired_at: float
    outcome: OperationOutcome | None = None
    exit_code: int | None = None


class ContextEvent(BaseModel, frozen=True):
    """One retained source-to-action rule with disposable runtime readiness."""

    model_config = ConfigDict(extra="forbid")

    event_id: SubscriptionId
    owner_context_id: ContextId
    origin: EventSubscriptionOrigin
    source: EventSourceSpecView
    action: MsgActionSpec | CodeActionSpec | SpawnActionView = Field(
        discriminator="kind"
    )
    status: EventSubscriptionStatus
    source_runtime: EventSourceRuntimeStatus
    fire_count: int = Field(ge=0)
    registered_at: float
    next_fire_at: float | None = None
    last_fired_at: float | None = None
    name: SubscriptionName = None
    last_run: EventLastRunView | None = None
    pause_reason: SpawnHoldReason | None = None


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
    """One fire and its effect outcome when a canonical Operation owns one.

    A message action has no Operation outcome. Its fire, input delivery and
    consumption remain separate facts from the Context's goal result.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActivityKind.FIRED] = EventActivityKind.FIRED
    activity_id: MessageId
    event_id: SubscriptionId
    occurred_at: float
    occurrence: EventSourceValueView
    execution: EventActionExecutionView
    outcome: OperationOutcome | None = None


EventActivityView = Annotated[
    EventSourceRejectedView | EventFiredView,
    Field(discriminator="kind"),
]


class ContextEventListResponse(RootModel[tuple[ContextEvent, ...]]):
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
    "EventLastRunView",
    "EventMsgExecutionView",
    "EventScheduleListResponse",
    "EventScheduleOccurrenceView",
    "EventSourceRejectedView",
    "EventSourceRuntimeStatus",
    "EventSourceSpecView",
    "WebhookEventSourceView",
)
