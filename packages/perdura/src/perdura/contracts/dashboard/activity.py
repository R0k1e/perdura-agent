"""Frozen Work Activity facts and exact current-detail destinations."""

from __future__ import annotations

from enum import StrEnum, unique
from math import isfinite
from typing import Annotated, Literal, Self

from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.notice.message_name import MessageName
from perdura.abi.observability import ObservedStepTerminalKind
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.events import (
    EventActionKind,
    EventSourceKind,
    FileEventSource,
    SpawnHoldReason,
    SubscriptionId,
    TimerEventSource,
)
from perdura.abi.plugin.interaction_protocol import ApprovalDecision, InteractionIntent
from perdura.abi.plugin.permission import PermissionRequest
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.contracts.dashboard.contexts import DashboardContextResultView
from perdura.contracts.dashboard.steps import DashboardStepTerminalErrorView
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

ACTIVITY_PROJECTION_VERSION = 3


@unique
class DashboardWorkActivityCategory(StrEnum):
    PROGRESS = "progress"
    RESULTS = "results"
    DECISIONS = "decisions"


@unique
class DashboardWorkActivityFilter(StrEnum):
    ALL = "all"
    BRIEFING = "briefing"
    WORK = "work"
    PLAN = "plan"
    STEPS = "steps"
    EVENTS = "events"
    RESULTS = "results"
    DECISIONS = "decisions"
    REPLIES = "replies"


@unique
class DashboardWorkActivityKind(StrEnum):
    CREATION = "creation"
    WORK_CHANGE = "work_change"
    STEP_OUTCOME = "step_outcome"
    GOAL_RETURNED = "goal_returned"
    STEP = "step"
    RESULT_SUBMISSION = "result_submission"
    INTERACTION_REQUEST = "interaction_request"
    INTERACTION_RESPONSE = "interaction_response"
    EVENT_FIRED = "event_fired"
    EVENT_SOURCE_REJECTED = "event_source_rejected"


@unique
class DashboardWorkActivityOrdering(StrEnum):
    RECORDED_TIME_DESC_WITH_CREATION_ANCHOR = "recorded_time_desc_with_creation_anchor"
    RECORDED_TIME_DESC = "recorded_time_desc"


@unique
class DashboardWorkActivityDetailKind(StrEnum):
    STEP = "step"
    RESULT = "result"
    CHANNEL_MESSAGE = "channel_message"
    EVENT_ACTIVITY = "event_activity"
    RAW_MESSAGE = "raw_message"


@unique
class DashboardWorkActivityDetailObservation(StrEnum):
    CURRENT = "current"


class _ActivityView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def validate_activity_time_bounds(since: float | None, until: float | None) -> None:
    """Refuse a recorded-time window that is not finite, non-negative and ordered."""
    for bound in (since, until):
        if bound is not None and (
            isinstance(bound, bool) or not isfinite(bound) or bound < 0
        ):
            raise ValueError("Activity time bounds must be finite non-negative seconds")
    if since is not None and until is not None and since >= until:
        raise ValueError("Activity time window must start before it ends")


class _Detail(_ActivityView):
    context_id: ContextId
    observation: DashboardWorkActivityDetailObservation = (
        DashboardWorkActivityDetailObservation.CURRENT
    )


class DashboardWorkActivityStepDetail(_Detail):
    kind: Literal[DashboardWorkActivityDetailKind.STEP] = (
        DashboardWorkActivityDetailKind.STEP
    )
    run_id: RunId
    step_id: StepId


class DashboardWorkActivityResultDetail(_Detail):
    kind: Literal[DashboardWorkActivityDetailKind.RESULT] = (
        DashboardWorkActivityDetailKind.RESULT
    )
    result_id: MessageId


class DashboardWorkActivityMessageDetail(_Detail):
    kind: Literal[DashboardWorkActivityDetailKind.CHANNEL_MESSAGE] = (
        DashboardWorkActivityDetailKind.CHANNEL_MESSAGE
    )
    channel_id: ChannelId
    message_id: MessageId


class DashboardWorkActivityEventDetail(_Detail):
    kind: Literal[DashboardWorkActivityDetailKind.EVENT_ACTIVITY] = (
        DashboardWorkActivityDetailKind.EVENT_ACTIVITY
    )
    event_id: SubscriptionId
    activity_id: MessageId


class DashboardWorkActivityRawMessageDetail(_Detail):
    kind: Literal[DashboardWorkActivityDetailKind.RAW_MESSAGE] = (
        DashboardWorkActivityDetailKind.RAW_MESSAGE
    )
    message_id: MessageId


DashboardWorkActivityDetail = Annotated[
    DashboardWorkActivityStepDetail
    | DashboardWorkActivityResultDetail
    | DashboardWorkActivityMessageDetail
    | DashboardWorkActivityEventDetail
    | DashboardWorkActivityRawMessageDetail,
    Field(discriminator="kind"),
]


class DashboardWorkActivityTerminal(_ActivityView):
    message_id: MessageId
    source_seq: int = Field(ge=1)
    recorded_at: OccurredAt = Field(allow_inf_nan=False)
    kind: ObservedStepTerminalKind
    error: DashboardStepTerminalErrorView | None = None
    # The Step ended because a call of its own was waiting for an approval that
    # its compute budget could not cover. The call did not run.
    waiting_for_approval: bool | None = None
    # The Host stopped before any of this Step's code began. Nothing ran, and
    # its Run continued with a fresh Step; it is not a failure.
    interrupted: bool | None = None


@unique
class DashboardWorkActivityAssociationAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class DashboardWorkActivityPlanReference(_ActivityView):
    context_id: ContextId
    work_item_id: WorkItemId
    title: str | None


class DashboardWorkActivityResultReference(_ActivityView):
    context_id: ContextId
    result_id: MessageId
    title: str | None
    version: int | None = Field(ge=1)


class DashboardWorkActivityPlanAssociations(_ActivityView):
    availability: DashboardWorkActivityAssociationAvailability
    references: tuple[DashboardWorkActivityPlanReference, ...]


class DashboardWorkActivityResultAssociations(_ActivityView):
    availability: DashboardWorkActivityAssociationAvailability
    references: tuple[DashboardWorkActivityResultReference, ...]


class DashboardWorkActivityAssociations(_ActivityView):
    plans: DashboardWorkActivityPlanAssociations
    results: DashboardWorkActivityResultAssociations


class _ActivityItem(_ActivityView):
    associations: DashboardWorkActivityAssociations
    context_id: ContextId
    message_id: MessageId
    source_seq: int = Field(ge=1)
    source_subposition: int | None = Field(default=None, lt=0)
    recorded_at: OccurredAt = Field(allow_inf_nan=False)


# A webhook source is stated by its kind alone: its endpoint is transport detail.
DashboardWorkActivityEventSource = (
    Annotated[TimerEventSource, Field(discriminator="schedule")]
    | FileEventSource
    | None
)


@unique
class DashboardWorkActivityWaitKind(StrEnum):
    TIME = "time"
    ANSWER = "answer"
    REPLY = "reply"
    EVENT = "event"
    HANDLE = "handle"
    OPERATION = "operation"
    MESSAGE = "message"


class DashboardWorkActivityWaitTime(_ActivityView):
    kind: Literal[DashboardWorkActivityWaitKind.TIME] = (
        DashboardWorkActivityWaitKind.TIME
    )
    at: OccurredAt = Field(allow_inf_nan=False)


class DashboardWorkActivityWaitAnswer(_ActivityView):
    """A person's answer to the exact request the wait replies to."""

    kind: Literal[DashboardWorkActivityWaitKind.ANSWER] = (
        DashboardWorkActivityWaitKind.ANSWER
    )
    request_kind: InteractionIntent
    # The request message this wait replies to. Grouping uses this id and no other coincidence.
    request_message_id: MessageId
    title: str | None = Field(default=None, min_length=1)
    permissions: tuple[PermissionRequest, ...] = ()


class DashboardWorkActivityWaitReply(_ActivityView):
    kind: Literal[DashboardWorkActivityWaitKind.REPLY] = (
        DashboardWorkActivityWaitKind.REPLY
    )


class DashboardWorkActivityWaitEvent(_ActivityView):
    kind: Literal[DashboardWorkActivityWaitKind.EVENT] = (
        DashboardWorkActivityWaitKind.EVENT
    )
    event_id: SubscriptionId
    source_kind: EventSourceKind | None
    source: DashboardWorkActivityEventSource


class DashboardWorkActivityWaitHandle(_ActivityView):
    kind: Literal[DashboardWorkActivityWaitKind.HANDLE] = (
        DashboardWorkActivityWaitKind.HANDLE
    )
    handle_kind: HandleIdentityKind
    label: str | None


class DashboardWorkActivityWaitOperation(_ActivityView):
    kind: Literal[DashboardWorkActivityWaitKind.OPERATION] = (
        DashboardWorkActivityWaitKind.OPERATION
    )
    tool_names: tuple[str, ...]
    count: int = Field(ge=1)


class DashboardWorkActivityWaitMessage(_ActivityView):
    kind: Literal[DashboardWorkActivityWaitKind.MESSAGE] = (
        DashboardWorkActivityWaitKind.MESSAGE
    )


DashboardWorkActivityWaitSubject = Annotated[
    DashboardWorkActivityWaitTime
    | DashboardWorkActivityWaitAnswer
    | DashboardWorkActivityWaitReply
    | DashboardWorkActivityWaitEvent
    | DashboardWorkActivityWaitHandle
    | DashboardWorkActivityWaitOperation
    | DashboardWorkActivityWaitMessage,
    Field(discriminator="kind"),
]


class DashboardWorkActivityWait(_ActivityView):
    """What one registered wait waits for, in the order it was declared."""

    subjects: tuple[DashboardWorkActivityWaitSubject, ...] = Field(min_length=1)
    registered_at: OccurredAt = Field(allow_inf_nan=False)
    deadline_at: OccurredAt | None = None


class DashboardWorkActivityCreation(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.CREATION] = (
        DashboardWorkActivityKind.CREATION
    )
    category: Literal[DashboardWorkActivityCategory.PROGRESS] = (
        DashboardWorkActivityCategory.PROGRESS
    )
    detail: DashboardWorkActivityRawMessageDetail


class DashboardWorkActivityWorkChange(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.WORK_CHANGE] = (
        DashboardWorkActivityKind.WORK_CHANGE
    )
    category: Literal[DashboardWorkActivityCategory.PROGRESS] = (
        DashboardWorkActivityCategory.PROGRESS
    )
    message_name: MessageName
    work_item_ids: tuple[WorkItemId, ...] = Field(min_length=1)
    # The plan item's current goal, also when the fact itself does not state it.
    goal: str | None = None
    prerequisite_goal: str | None = None
    wait: DashboardWorkActivityWait | None = None
    resolution_message_ids: tuple[MessageId, ...] | None = None
    cancellation_outcome: WorkCancellationOutcome | None = None
    note: str | None = None
    execution: DashboardWorkActivityStepDetail | None = None
    detail: DashboardWorkActivityRawMessageDetail


class DashboardWorkActivityStep(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.STEP] = DashboardWorkActivityKind.STEP
    category: Literal[DashboardWorkActivityCategory.PROGRESS] = (
        DashboardWorkActivityCategory.PROGRESS
    )
    run_id: RunId
    step_id: StepId
    step_seq: int = Field(ge=0)
    run_wake_message_id: MessageId | None = None
    intent_summary: str | None = None
    work_item_ids: tuple[WorkItemId, ...] = ()
    terminal: DashboardWorkActivityTerminal | None = None
    detail: DashboardWorkActivityStepDetail

    @model_validator(mode="after")
    def validate_terminal_summary(self) -> Self:
        if self.intent_summary is not None and self.terminal is None:
            raise ValueError("Recorded execution summary requires terminal evidence")
        return self


class DashboardWorkActivityStepOutcome(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.STEP_OUTCOME] = (
        DashboardWorkActivityKind.STEP_OUTCOME
    )
    category: Literal[DashboardWorkActivityCategory.PROGRESS] = (
        DashboardWorkActivityCategory.PROGRESS
    )
    run_id: RunId
    step_id: StepId
    step_seq: int = Field(ge=0)
    intent_summary: str | None = None
    work_item_ids: tuple[WorkItemId, ...] = ()
    terminal: DashboardWorkActivityTerminal
    detail: DashboardWorkActivityStepDetail


class DashboardWorkActivityTrigger(StrEnum):
    MESSAGE = "message"
    WORK_ITEM = "work_item"
    SCHEDULE = "schedule"
    FILE = "file"
    WEBHOOK = "webhook"


class DashboardWorkActivityGoalReturned(_ActivityItem):
    """The Context's goal returned, with or without a value: its job finished.

    Projected from the Step exit that returned, which is what settled the goal.
    """

    kind: Literal[DashboardWorkActivityKind.GOAL_RETURNED] = (
        DashboardWorkActivityKind.GOAL_RETURNED
    )
    category: Literal[DashboardWorkActivityCategory.PROGRESS] = (
        DashboardWorkActivityCategory.PROGRESS
    )
    run_title: str
    trigger: DashboardWorkActivityTrigger
    produced: bool
    result_count: int = Field(ge=0)
    run_id: RunId
    step_id: StepId
    step_seq: int = Field(ge=0)
    detail: DashboardWorkActivityStepDetail


class DashboardWorkActivityResultSubmission(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.RESULT_SUBMISSION] = (
        DashboardWorkActivityKind.RESULT_SUBMISSION
    )
    category: Literal[DashboardWorkActivityCategory.RESULTS] = (
        DashboardWorkActivityCategory.RESULTS
    )
    title: str = Field(min_length=1)
    version: int = Field(ge=1)
    work_item_id: WorkItemId | None
    source_context_id: ContextId | None
    source_run_id: RunId | None
    detail: DashboardWorkActivityResultDetail
    # The immutable version committed by this fact, projected from that payload.
    result: DashboardContextResultView | None = None

    @model_validator(mode="after")
    def validate_provenance(self) -> Self:
        if (self.source_context_id is None) != (self.source_run_id is None):
            raise ValueError("Submission provenance requires its Context/Run pair")
        return self


class DashboardWorkActivityInteractionRequest(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.INTERACTION_REQUEST] = (
        DashboardWorkActivityKind.INTERACTION_REQUEST
    )
    category: Literal[DashboardWorkActivityCategory.DECISIONS] = (
        DashboardWorkActivityCategory.DECISIONS
    )
    channel_id: ChannelId
    request_kind: InteractionIntent
    title: str | None = Field(default=None, min_length=1)
    permissions: tuple[PermissionRequest, ...] = ()
    # Current availability, including a response that happened outside the selected period.
    current_handling: InteractionRequestLifecycleState | None = None
    detail: DashboardWorkActivityMessageDetail


class DashboardWorkActivityApprovalSummary(_ActivityView):
    intent: Literal[InteractionIntent.APPROVAL] = InteractionIntent.APPROVAL
    decision: ApprovalDecision


class DashboardWorkActivityConfirmationSummary(_ActivityView):
    intent: Literal[InteractionIntent.CONFIRMATION] = InteractionIntent.CONFIRMATION
    confirmed: bool


class DashboardWorkActivityInputSummary(_ActivityView):
    intent: Literal[InteractionIntent.COLLECT_INPUT] = InteractionIntent.COLLECT_INPUT
    rejected: bool


class DashboardWorkActivitySecretSummary(_ActivityView):
    intent: Literal[InteractionIntent.COLLECT_SECRET] = InteractionIntent.COLLECT_SECRET
    rejected: bool


class DashboardWorkActivityChooseOneSummary(_ActivityView):
    intent: Literal[InteractionIntent.CHOOSE_ONE] = InteractionIntent.CHOOSE_ONE
    # The label of the option the person chose, and any text they gave instead or besides.
    selected_label: str | None = None
    custom_text: str = ""


class DashboardWorkActivityChooseManySummary(_ActivityView):
    intent: Literal[InteractionIntent.CHOOSE_MANY] = InteractionIntent.CHOOSE_MANY
    selected_labels: tuple[str, ...] = ()
    custom_text: str = ""


DashboardWorkActivityResponseSummary = Annotated[
    DashboardWorkActivityApprovalSummary
    | DashboardWorkActivityConfirmationSummary
    | DashboardWorkActivityInputSummary
    | DashboardWorkActivitySecretSummary
    | DashboardWorkActivityChooseOneSummary
    | DashboardWorkActivityChooseManySummary,
    Field(discriminator="intent"),
]


class DashboardWorkActivityInteractionResponse(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.INTERACTION_RESPONSE] = (
        DashboardWorkActivityKind.INTERACTION_RESPONSE
    )
    category: Literal[DashboardWorkActivityCategory.DECISIONS] = (
        DashboardWorkActivityCategory.DECISIONS
    )
    channel_id: ChannelId
    request_message_id: MessageId
    request_title: str | None = Field(default=None, min_length=1)
    request_permissions: tuple[PermissionRequest, ...] = ()
    summary: DashboardWorkActivityResponseSummary
    detail: DashboardWorkActivityMessageDetail
    # The Host answered from the person's saved rules or access level.
    answered_by_policy: bool = False


@unique
class DashboardSpawnActivityStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    OUTCOME_UNKNOWN = "outcome_unknown"
    COALESCED = "coalesced"


class DashboardSpawnActivity(_ActivityView):
    subscription_name: str | None = None
    occurrence_count: int = Field(ge=1)
    attempted_count: int = Field(ge=0)
    coalesced_count: int = Field(ge=0)
    latest_status: DashboardSpawnActivityStatus
    pause_reason: SpawnHoldReason | None = None
    executing_seconds: float = Field(ge=0, allow_inf_nan=False)
    model_calls: int = Field(default=0, ge=0, le=0)


class DashboardWorkActivityEventFired(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.EVENT_FIRED] = (
        DashboardWorkActivityKind.EVENT_FIRED
    )
    category: Literal[DashboardWorkActivityCategory.PROGRESS] = (
        DashboardWorkActivityCategory.PROGRESS
    )
    event_id: SubscriptionId
    source_kind: EventSourceKind
    source: DashboardWorkActivityEventSource = None
    action_kind: EventActionKind
    spawn: DashboardSpawnActivity | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    detail: DashboardWorkActivityEventDetail


class DashboardWorkActivityEventSourceRejected(_ActivityItem):
    kind: Literal[DashboardWorkActivityKind.EVENT_SOURCE_REJECTED] = (
        DashboardWorkActivityKind.EVENT_SOURCE_REJECTED
    )
    category: Literal[DashboardWorkActivityCategory.PROGRESS] = (
        DashboardWorkActivityCategory.PROGRESS
    )
    event_id: SubscriptionId
    source_kind: EventSourceKind
    source: DashboardWorkActivityEventSource = None
    detail: DashboardWorkActivityEventDetail


DashboardWorkActivityItem = Annotated[
    DashboardWorkActivityCreation
    | DashboardWorkActivityWorkChange
    | DashboardWorkActivityStepOutcome
    | DashboardWorkActivityGoalReturned
    | DashboardWorkActivityStep
    | DashboardWorkActivityResultSubmission
    | DashboardWorkActivityInteractionRequest
    | DashboardWorkActivityInteractionResponse
    | DashboardWorkActivityEventFired
    | DashboardWorkActivityEventSourceRejected,
    Field(discriminator="kind"),
]


@unique
class DashboardWorkActivityCreationEvidence(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"


class DashboardWorkActivityPage(_ActivityView):
    context_id: ContextId
    filter: DashboardWorkActivityFilter
    work_item_id: WorkItemId | None = None
    event_id: SubscriptionId | None = None
    creation_evidence: DashboardWorkActivityCreationEvidence
    projection_version: int = Field(
        default=ACTIVITY_PROJECTION_VERSION,
        ge=ACTIVITY_PROJECTION_VERSION,
        le=ACTIVITY_PROJECTION_VERSION,
    )
    source_high_water: int = Field(ge=0)
    ordering: DashboardWorkActivityOrdering = (
        DashboardWorkActivityOrdering.RECORDED_TIME_DESC_WITH_CREATION_ANCHOR
    )
    items: tuple[DashboardWorkActivityItem, ...]
    next_cursor: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_frozen_facts(self) -> Self:
        if self.work_item_id is not None and self.event_id is not None:
            raise ValueError("Activity selects one WorkItem or event scope")
        includes_creation = (
            self.filter
            in (DashboardWorkActivityFilter.ALL, DashboardWorkActivityFilter.WORK)
            and self.work_item_id is None
            and self.event_id is None
        )
        if includes_creation == (
            self.creation_evidence
            is DashboardWorkActivityCreationEvidence.NOT_APPLICABLE
        ):
            raise ValueError(
                "Creation evidence must match the selected activity filter"
            )
        for item in self.items:
            if (
                item.context_id != self.context_id
                or item.detail.context_id != self.context_id
            ):
                raise ValueError("Activity and detail must belong to the page Context")
            _validate_frozen_item(item, self.source_high_water)
        return self


class DashboardActivitySource(_ActivityView):
    context_id: ContextId = Field(min_length=1)
    high_water: int = Field(ge=0)


class DashboardActivityPosition(_ActivityView):
    recorded_at: float = Field(ge=0, allow_inf_nan=False)
    context_id: ContextId = Field(min_length=1)
    source_seq: int = Field(ge=1)
    source_subposition: int | None = Field(default=None, lt=0)

    def key(self) -> tuple[float, ContextId, int, int]:
        return (
            self.recorded_at,
            self.context_id,
            self.source_seq,
            self.source_subposition or 0,
        )


class DashboardGlobalActivityCursor(_ActivityView):
    projection_version: int = Field(
        default=ACTIVITY_PROJECTION_VERSION,
        ge=ACTIVITY_PROJECTION_VERSION,
        le=ACTIVITY_PROJECTION_VERSION,
    )
    filter: DashboardWorkActivityFilter
    since: float | None = None
    until: float | None = None
    workspace_id: ContextId | None = None
    sources: tuple[DashboardActivitySource, ...] = Field(min_length=1)
    before: DashboardActivityPosition

    @model_validator(mode="after")
    def validate_frozen_sources(self) -> Self:
        validate_activity_time_bounds(self.since, self.until)
        owners = {source.context_id: source.high_water for source in self.sources}
        if len(owners) != len(self.sources):
            raise ValueError("Global activity owners must be unique")
        if (
            self.before.context_id not in owners
            or self.before.source_seq > owners[self.before.context_id]
        ):
            raise ValueError("Global activity position exceeds its frozen owner")
        return self


class DashboardGlobalActivityQuery(_ActivityView):
    workspace_id: ContextId | None = None
    filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK
    since: float | None = None
    until: float | None = None
    limit: int = Field(default=50, ge=1, le=1000)
    cursor: DashboardGlobalActivityCursor | None = None

    @model_validator(mode="after")
    def validate_time_bounds(self) -> Self:
        validate_activity_time_bounds(self.since, self.until)
        return self


class DashboardGlobalActivityPage(_ActivityView):
    filter: DashboardWorkActivityFilter
    projection_version: int = Field(
        default=ACTIVITY_PROJECTION_VERSION,
        ge=ACTIVITY_PROJECTION_VERSION,
        le=ACTIVITY_PROJECTION_VERSION,
    )
    sources: tuple[DashboardActivitySource, ...]
    ordering: Literal[DashboardWorkActivityOrdering.RECORDED_TIME_DESC] = (
        DashboardWorkActivityOrdering.RECORDED_TIME_DESC
    )
    items: tuple[DashboardWorkActivityItem, ...]
    next_cursor: DashboardGlobalActivityCursor | None = None

    @model_validator(mode="after")
    def validate_frozen_page(self) -> Self:
        owners = {source.context_id: source.high_water for source in self.sources}
        if len(owners) != len(self.sources):
            raise ValueError("Global activity owners must be unique")
        for item in self.items:
            if (
                item.context_id not in owners
                or item.source_seq > owners[item.context_id]
            ):
                raise ValueError("Global activity exceeds its frozen owner")
            _validate_frozen_item(item, owners[item.context_id])
        if self.next_cursor is not None and (
            self.next_cursor.filter != self.filter
            or self.next_cursor.sources != self.sources
        ):
            raise ValueError("Global activity continuation belongs to another query")
        return self


def _validate_frozen_item(item: DashboardWorkActivityItem, high_water: int) -> None:
    if item.detail.context_id != item.context_id:
        raise ValueError("Activity detail belongs to another Context")
    references = (
        *item.associations.plans.references,
        *item.associations.results.references,
    )
    if any(reference.context_id != item.context_id for reference in references):
        raise ValueError("Activity associations must belong to the item Context")
    if isinstance(
        item,
        (
            DashboardWorkActivityStep,
            DashboardWorkActivityResultSubmission,
            DashboardWorkActivityWorkChange,
            DashboardWorkActivityStepOutcome,
        ),
    ):
        associated_plan_ids = {
            reference.work_item_id for reference in item.associations.plans.references
        }
        if isinstance(item, DashboardWorkActivityResultSubmission):
            work_ids = () if item.work_item_id is None else (item.work_item_id,)
        else:
            work_ids = item.work_item_ids
        if not set(work_ids).issubset(associated_plan_ids):
            raise ValueError(
                "Activity associations must retain recorded WorkItem identities"
            )
    if (
        isinstance(item, DashboardWorkActivityWorkChange)
        and item.execution is not None
        and item.execution.context_id != item.context_id
    ):
        raise ValueError("Work change execution belongs to another Context")
    if item.source_seq > high_water:
        raise ValueError("Activity fact exceeds the frozen high-water")
    if (
        isinstance(item, (DashboardWorkActivityStep, DashboardWorkActivityStepOutcome))
        and item.terminal is not None
        and item.terminal.source_seq > high_water
    ):
        raise ValueError("Step terminal exceeds the frozen high-water")
