"""Dashboard projections over native Context facts, never a second state store."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.abi.context import (
    ContextGoal,
    ContextGoalStatus,
    ContextLifecycle,
    ContextTitleSource,
)
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_owned_operations import WorkWaitKind
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.plugin.events import (
    FileEventSource,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WebhookEventSource,
)
from perdura.abi.plugin.permission import PermissionRequest
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import HandlePublicIdentity
from perdura.contracts.dashboard.descriptors import DashboardBridgeSpecView
from perdura.contracts.dashboard.filesystem import DashboardRecordedFileLocation
from perdura.contracts.dashboard.runs import DashboardRunSummaryView, DashboardStepRef
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.dashboard_seen import DashboardSeenKind
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DashboardDescriptorId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    PluginVersion,
    ResourceId,
    RunId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _ContextView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DashboardContextCreateRequest(_ContextView):
    name: str | None = Field(default=None, min_length=1)
    goal: ContextGoal = ""
    # An existing Host folder the workspace works in; omitted for its own one.
    folder: str | None = Field(default=None, min_length=1)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str | None) -> str:
        if value is None or not value.strip():
            raise ValueError("Context name must not be blank")
        return value.strip()

    @model_validator(mode="after")
    def require_name_or_goal(self) -> DashboardContextCreateRequest:
        if self.name is None and not self.goal.strip():
            raise ValueError("Context creation requires a name or a nonblank goal")
        return self


@unique
class DashboardContextAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


@unique
class DashboardContextWorkPhase(StrEnum):
    READY = "ready"
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class DashboardResponsibleBindingView(_ContextView):
    endpoint_id: EndpointId
    display_name: str
    role: str
    driver: LlmDriverSpec


class DashboardUnreadLocationView(_ContextView):
    """The first Message the reader has not read, and the Channel it was sent in."""

    channel_id: ChannelId
    message_id: MessageId


@unique
class DashboardFiringsHeldUntil(StrEnum):
    """What admits the work a settled goal's held firings wait for."""

    # Try again on the failed execution.
    RETRY = "retry"
    # A message to the Agent, or a goal revision.
    MESSAGE = "message"


class DashboardProviderRetryView(_ContextView):
    """The live execution waits to ask its model provider again."""

    # The attempts the request has made so far, each of them failed.
    attempts: int = Field(ge=1)
    # When the next attempt starts, as the retry recorded it.
    next_attempt_at: OccurredAt


class DashboardCodeWait(StrEnum):
    REPLY = "reply"
    WORK_ITEM = "work_item"
    DOWNLOAD = "download"
    OPERATION = "operation"


class DashboardCodeExecutionView(_ContextView):
    active: bool
    queued: int = Field(ge=0)
    waits: tuple[DashboardCodeWait, ...] = ()


class DashboardContextDirectoryItemView(_ContextView):
    context_id: ContextId
    parent_context_id: ContextId | None
    # The layer the Context recorded when it was created.
    layer: AgentRole
    title: str | None
    title_is_fallback: bool | None = None
    descendant_context_ids: tuple[ContextId, ...] | None = None
    goal: str | None
    lifecycle: ContextLifecycle | None
    revision: int | None = Field(ge=0)
    availability: DashboardContextAvailability
    created_at: OccurredAt | None = None
    latest_step_activity_at: OccurredAt | None = None
    created_from_step: DashboardStepRef | None = None
    unavailable_reason: str | None = None
    # Which owner cannot open (this Context or the ancestor it depends on),
    # why, what failed for an owner_failed cause, and the Plugin packages
    # a missing-package cause names.
    unavailable_context_id: ContextId | None = None
    unavailable_cause: ContextUnavailableCause | None = None
    unavailable_failure: ContextOwnerFailure | None = None
    unavailable_plugins: tuple[str, ...] | None = None
    cursor: MessageLogCursor | None = None
    responsible: DashboardResponsibleBindingView | None = None
    pending_request_count: int | None = Field(default=None, ge=0)
    unread_count: int | None = Field(default=None, ge=0)
    first_unread: DashboardUnreadLocationView | None = None
    latest_unread_excerpt: str | None = None
    failed_run_count: int | None = Field(default=None, ge=0)
    active_work_item_count: int | None = Field(default=None, ge=0)
    result_head_count: int | None = Field(default=None, ge=0)
    contextual_preview: (
        DashboardContextRequestView | DashboardContextResultView | None
    ) = None
    latest_run: DashboardRunSummaryView | None = None
    # The earliest next fire of the Context's active Agent timer subscriptions.
    next_timer_fire_at: OccurredAt | None = None
    # The Agent is parked with nothing to await but someone speaking.
    waits_only_for_reply: bool = False
    # Its subscriptions' firings arrive but admit no work until the person acts.
    firings_held_until: DashboardFiringsHeldUntil | None = None
    # The person paused it: nothing runs until they resume it. Absent for a
    # Context whose current state was not read.
    paused: bool | None = None
    # The model request its live Step waits to send again, the fact the
    # workspace's progress states, so a listed workspace reads as waiting.
    provider_retry: DashboardProviderRetryView | None = None
    code_execution: DashboardCodeExecutionView | None = None

    @model_validator(mode="after")
    def valid_availability(self) -> DashboardContextDirectoryItemView:
        if self.availability is DashboardContextAvailability.AVAILABLE and any(
            value is None
            for value in (
                self.title,
                self.goal,
                self.lifecycle,
                self.revision,
                self.cursor,
            )
        ):
            raise ValueError(
                "Available Context requires its current metadata and cursor"
            )
        if (
            self.availability is DashboardContextAvailability.UNAVAILABLE
            and not self.unavailable_reason
        ):
            raise ValueError("Unavailable Context requires an explicit reason")
        return self


class DashboardContextDirectoryView(_ContextView):
    observed_at: OccurredAt
    items: tuple[DashboardContextDirectoryItemView, ...]


class DashboardPersonalContextView(_ContextView):
    context_id: ContextId
    title: str | None = None
    responsible: DashboardResponsibleBindingView | None


class DashboardWorkspaceFolderView(_ContextView):
    """The existing Host folder a workspace works in, which Perdura never owns."""

    path: str = Field(min_length=1)
    git_repository: bool


class DashboardContextDetailView(_ContextView):
    context_id: ContextId
    parent_context_id: ContextId | None
    # The layer the Context recorded when it was created.
    layer: AgentRole
    title: str
    title_source: ContextTitleSource = ContextTitleSource.UNKNOWN
    goal: str
    lifecycle: ContextLifecycle
    revision: int = Field(ge=0)
    cursor: MessageLogCursor
    observed_at: OccurredAt
    responsible: DashboardResponsibleBindingView | None
    application_count: int = Field(ge=0)
    created_at: OccurredAt | None = None
    created_from_step: DashboardStepRef | None = None
    workspace_folder: DashboardWorkspaceFolderView | None = None
    # Perdura reclaimed this closed workspace; a person's message reopens it.
    reopens_on_message: bool = False


class DashboardContextResourceRefView(_ContextView):
    resource_id: ResourceId
    name: str
    media_type: str | None = None
    location: DashboardRecordedFileLocation | None = None


class DashboardContextResultView(_ContextView):
    context_id: ContextId
    result_id: MessageId
    source_context_id: ContextId | None
    source_run_id: RunId | None
    title: str
    resources: tuple[DashboardContextResourceRefView, ...] = Field(min_length=1)
    # The resource a reader shows as the body: the first Markdown, else plain-text, file.
    primary_resource_id: ResourceId | None
    work_item_id: WorkItemId | None
    series_id: MessageId | None = None
    version: int = Field(ge=1)
    committed_at: OccurredAt
    # The person has not viewed this version; set by the reads that know the person.
    unseen: bool = False


class DashboardContextResultListView(_ContextView):
    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    items: tuple[DashboardContextResultView, ...]
    next_cursor: MessageLogCursor | None = None

    @model_validator(mode="after")
    def valid_owners(self) -> DashboardContextResultListView:
        if any(item.context_id != self.context_id for item in self.items):
            raise ValueError("Submission list contains a foreign Context")
        return self


class DashboardWorkspaceResultSourceView(_ContextView):
    context_id: ContextId
    cursor: MessageLogCursor


class DashboardWorkspaceResultListView(_ContextView):
    workspace_context_id: ContextId
    observed_at: OccurredAt
    sources: tuple[DashboardWorkspaceResultSourceView, ...]
    items: tuple[DashboardContextResultView, ...]


class DashboardContextResultDetailView(_ContextView):
    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    submission: DashboardContextResultView
    versions: tuple[DashboardContextResultView, ...]


class DashboardContextEvidenceRefView(_ContextView):
    message_id: MessageId
    channel_id: ChannelId | None


class DashboardDeadlineWorkWaitView(_ContextView):
    kind: Literal[WorkWaitKind.DEADLINE]
    due_at: OccurredAt


class DashboardMessageWorkWaitMatchView(_ContextView):
    reply_to: MessageId | None
    cel_condition: CelCondition | None
    awaited_identity: HandlePublicIdentity | None


class DashboardMessageWorkWaitView(_ContextView):
    kind: Literal[WorkWaitKind.MESSAGE]
    matches: tuple[DashboardMessageWorkWaitMatchView, ...]
    deadline_at: OccurredAt | None


class DashboardOperationWorkWaitView(_ContextView):
    kind: Literal[WorkWaitKind.OPERATION]
    operation_ids: tuple[OperationId, ...]
    deadline_at: OccurredAt | None


class DashboardContextWorkWaitView(_ContextView):
    run_id: RunId
    registration_id: MessageId
    condition_failure_reported: bool
    wait: Annotated[
        DashboardDeadlineWorkWaitView
        | DashboardMessageWorkWaitView
        | DashboardOperationWorkWaitView,
        Field(discriminator="kind"),
    ]


class DashboardContextWorkItemView(_ContextView):
    context_id: ContextId
    work_item_id: WorkItemId
    goal: str
    done_when: tuple[str, ...] | None
    phase: DashboardContextWorkPhase
    result_ids: tuple[MessageId, ...]
    result_version: int | None = None
    steps: tuple[DashboardStepRef, ...]
    refs: tuple[DashboardContextEvidenceRefView, ...]
    wait: DashboardContextWorkWaitView | None


class DashboardContextRequestView(_ContextView):
    context_id: ContextId
    channel_id: ChannelId
    message_id: MessageId
    # None for an approval nobody titled: the Dashboard states it from the
    # permissions.
    title: str | None
    description: str
    permissions: tuple[PermissionRequest, ...] = ()
    # When the request Message was recorded, so the person can tell which
    # question came first.
    asked_at: OccurredAt


class DashboardContextContinuationView(_ContextView):
    event_id: SubscriptionId
    source_message_id: MessageId
    source: (
        TimerAtSource
        | TimerEverySource
        | TimerCronSource
        | WebhookEventSource
        | FileEventSource
    )
    next_fire_at: OccurredAt | None


class DashboardContextPlanCountsView(_ContextView):
    total: int = Field(gt=0)
    completed: int = Field(ge=0)

    @model_validator(mode="after")
    def valid_counts(self) -> DashboardContextPlanCountsView:
        if self.completed > self.total:
            raise ValueError("Completed plan count cannot exceed total")
        return self


class DashboardContextProgressView(_ContextView):
    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    work_items: tuple[DashboardContextWorkItemView, ...]
    plan_counts: DashboardContextPlanCountsView | None
    pending_requests: tuple[DashboardContextRequestView, ...]
    # Current status, latest settlement and phase evidence; history has its own read.
    runs: tuple[DashboardRunSummaryView, ...]
    continuation_conditions: tuple[DashboardContextContinuationView, ...]
    # The finally failed Run the person is shown, by the one attention rule.
    attention_run_id: RunId | None
    # The Agent is parked with nothing to await but someone speaking.
    waits_only_for_reply: bool = False
    # Its subscriptions' firings arrive but admit no work until the person acts.
    firings_held_until: DashboardFiringsHeldUntil | None = None
    # The person paused it: nothing runs until they resume it. Absent for a
    # Context whose current state was not read.
    paused: bool | None = None
    provider_retry: DashboardProviderRetryView | None = None
    code_execution: DashboardCodeExecutionView | None = None

    @model_validator(mode="after")
    def valid_owners(self) -> DashboardContextProgressView:
        if any(item.context_id != self.context_id for item in self.work_items):
            raise ValueError("Plan contains a foreign Context item")
        if any(item.context_id != self.context_id for item in self.runs):
            raise ValueError("Progress contains a foreign Context execution")
        if any(item.context_id != self.context_id for item in self.pending_requests):
            raise ValueError("Progress contains a foreign Context request")
        return self


@unique
class DashboardJobCostBasis(StrEnum):
    """What a job's cost rests on; UNKNOWN means some request had no price."""

    BILLED = "billed"
    ESTIMATED = "estimated"
    SUBSCRIPTION = "subscription"
    UNKNOWN = "unknown"


class DashboardOriginatingRequestView(_ContextView):
    text: str
    sent_at: OccurredAt


class DashboardContextSummaryView(_ContextView):
    """One job's totals from recorded facts, as the receipt states them."""

    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    goal_status: ContextGoalStatus
    created_at: OccurredAt | None
    originating_requests: tuple[DashboardOriginatingRequestView, ...] = ()
    # When the goal returned or failed; None while it has no outcome.
    outcome_at: OccurredAt | None
    # Seconds from creation to the outcome, or to `observed_at` without one.
    elapsed_seconds: float | None = Field(default=None, ge=0)
    # Seconds the job had a request open to the person: from asking to the
    # answer, or to the end of the job for one still open. Overlaps count once.
    waiting_on_person_seconds: float = Field(ge=0)
    # Wall time the Agent spent executing: each settled Step's measured inference
    # plus execution time, and the time so far of a Step running at
    # `observed_at`. Never above `elapsed_seconds`.
    active_seconds: float = Field(ge=0)
    # Steps that have settled so far.
    step_count: int = Field(ge=0)
    request_count: int = Field(ge=0)
    open_request_count: int = Field(ge=0)
    # Input tokens include cached ones.
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_basis: DashboardJobCostBasis
    # None exactly when the basis is unknown.
    cost: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def valid_totals(self) -> DashboardContextSummaryView:
        if (self.cost is None) != (self.cost_basis is DashboardJobCostBasis.UNKNOWN):
            raise ValueError("A job cost is absent exactly when its basis is unknown")
        if self.open_request_count > self.request_count:
            raise ValueError("Open requests are a subset of the requests made")
        return self


class DashboardContextApplicationView(_ContextView):
    context_id: ContextId
    run_id: RunId | None
    id: DashboardDescriptorId
    title: str
    src: str
    content_revision: int = Field(ge=0)
    icon: str | None
    plugin_name: PluginName
    plugin_version: PluginVersion
    bridge: DashboardBridgeSpecView | None
    unavailable_reason: str | None
    # The person has not viewed this revision; set by the reads that know the person.
    unseen: bool = False


class DashboardMarkSeenRequest(_ContextView):
    """The version of a result head or application the person has just viewed."""

    kind: DashboardSeenKind
    subject: str = Field(min_length=1)
    version: int = Field(ge=0)


class DashboardSeenView(_ContextView):
    kind: DashboardSeenKind
    subject: str
    seen_version: int = Field(ge=0)


class DashboardContextApplicationListView(_ContextView):
    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    items: tuple[DashboardContextApplicationView, ...]


class DashboardApplicationListView(_ContextView):
    """The apps each open workspace owns, with the workspaces they were read from."""

    observed_at: OccurredAt
    items: tuple[DashboardContextApplicationView, ...]
    sources: tuple[DashboardContextDirectoryItemView, ...]


class DashboardContextAlertView(_ContextView):
    """One alert its Dashboard reader has not yet seen.

    Either an alert Message an Agent sent, or, with `delivery_failed`, a
    Message whose send failed after its Context's goal settled and that no
    execution has read yet.
    """

    context_id: ContextId
    channel_id: ChannelId
    message_id: MessageId
    excerpt: str
    occurred_at: OccurredAt
    delivery_failed: bool = False


class DashboardAttentionView(_ContextView):
    observed_at: OccurredAt
    pending_requests: tuple[DashboardContextRequestView, ...]
    alerts: tuple[DashboardContextAlertView, ...]
    failed_runs: tuple[DashboardRunSummaryView, ...]
    submissions: tuple[DashboardContextResultView, ...]
    sources: tuple[DashboardContextDirectoryItemView, ...]
