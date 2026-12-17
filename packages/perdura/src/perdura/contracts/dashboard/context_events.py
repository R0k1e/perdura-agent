"""Dashboard immutable Event subscription and activity read contracts."""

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
from perdura.contracts.public.events.views import (
    EventLastRunView,
    EventSpawnExecutionView,
    SpawnActionView,
)
from perdura.primitive.identities import ContextId, MessageId
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator


class DashboardWebhookEventSourceView(BaseModel, frozen=True):
    """Dashboard webhook source view carrying the URL its calls arrive on.

    ``ingress_url`` is derived per read from the instance's published base URL
    and the registered ingress route; it is never persisted, because a stored
    copy would outlive both.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventSourceKind.WEBHOOK] = EventSourceKind.WEBHOOK
    endpoint_id: str
    condition: CelCondition | None = None
    ingress_url: str


DashboardEventSourceSpecView = (
    Annotated[TimerEventSource, Field(discriminator="schedule")]
    | DashboardWebhookEventSourceView
    | FileEventSource
    | WorkItemEventSource
)
DashboardEventSourceValueView = Annotated[
    TimerEventValue | FileEventValue | WebhookEventValue | WorkItemEventValue,
    Field(discriminator="kind"),
]


class DashboardEventMsgExecutionView(BaseModel, frozen=True):
    """The owner a msg action addressed.

    Committing the fire is the whole action, so a msg fire has no later
    lifecycle: it names its owner and nothing else, and its ending is always
    the instant it occurred.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActionKind.MSG] = EventActionKind.MSG
    owner_context_id: ContextId


class DashboardEventCodeExecutionView(BaseModel, frozen=True):
    """The durable Operation this fire started."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActionKind.CODE] = EventActionKind.CODE
    operation_id: str | None = None
    phase: OperationPhase | None = None
    error: str | None = None


DashboardEventActionExecutionView = Annotated[
    DashboardEventMsgExecutionView
    | DashboardEventCodeExecutionView
    | EventSpawnExecutionView,
    Field(discriminator="kind"),
]


class DashboardContextEvent(BaseModel, frozen=True):
    """One retained source-to-action rule with disposable runtime readiness."""

    model_config = ConfigDict(extra="forbid")

    event_id: SubscriptionId
    owner_context_id: ContextId
    origin: EventSubscriptionOrigin
    source: DashboardEventSourceSpecView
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


class DashboardEventScheduleOccurrenceView(BaseModel, frozen=True):
    """One future timer occurrence projected from the current Context schedule."""

    model_config = ConfigDict(extra="forbid")

    event_id: SubscriptionId
    owner_context_id: ContextId
    scheduled_at: float

    @model_validator(mode="after")
    def _require_finite_timestamp(self) -> Self:
        if not math.isfinite(self.scheduled_at):
            raise ValueError(
                "DashboardEventScheduleOccurrenceView.scheduled_at must be finite; "
                f"scheduled_at={self.scheduled_at!r}"
            )
        return self


class DashboardEventSourceRejectedView(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActivityKind.SOURCE_REJECTED] = EventActivityKind.SOURCE_REJECTED
    activity_id: MessageId
    event_id: SubscriptionId
    occurred_at: float
    occurrence: DashboardEventSourceValueView
    rejection: str


class DashboardEventFiredView(BaseModel, frozen=True):
    """One committed fire: what occurred, what it started, and how that ended.

    ``outcome`` is the one field a reader consults to know whether this fire
    succeeded, and it means the same across every action kind. It is null while
    the action has not ended — still running, or never joined to this fire —
    neither of which is a success or a failure.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[EventActivityKind.FIRED] = EventActivityKind.FIRED
    activity_id: MessageId
    event_id: SubscriptionId
    occurred_at: float
    occurrence: DashboardEventSourceValueView
    execution: DashboardEventActionExecutionView
    outcome: OperationOutcome | None = None


DashboardEventActivityView = Annotated[
    DashboardEventSourceRejectedView | DashboardEventFiredView,
    Field(discriminator="kind"),
]


class DashboardContextEventListResponse(RootModel[tuple[DashboardContextEvent, ...]]):
    model_config = ConfigDict(frozen=True)


class DashboardEventActivityListResponse(
    RootModel[tuple[DashboardEventActivityView, ...]]
):
    model_config = ConfigDict(frozen=True)


class DashboardEventScheduleListResponse(
    RootModel[tuple[DashboardEventScheduleOccurrenceView, ...]]
):
    model_config = ConfigDict(frozen=True)


__all__ = (
    "DashboardContextEvent",
    "DashboardContextEventListResponse",
    "DashboardEventActionExecutionView",
    "DashboardEventActivityListResponse",
    "DashboardEventActivityView",
    "DashboardEventCodeExecutionView",
    "DashboardEventFiredView",
    "DashboardEventMsgExecutionView",
    "DashboardEventScheduleListResponse",
    "DashboardEventScheduleOccurrenceView",
    "DashboardEventSourceRejectedView",
    "DashboardEventSourceSpecView",
    "DashboardWebhookEventSourceView",
    "EventActivityKind",
    "EventSourceRuntimeStatus",
)


class DashboardEventCancellation(BaseModel, frozen=True):
    status: EventSubscriptionStatus
    context_id: ContextId
    event_id: SubscriptionId


class DashboardEventResumption(BaseModel, frozen=True):
    """A subscription the person resumed, and its status since."""

    status: EventSubscriptionStatus
    context_id: ContextId
    event_id: SubscriptionId
