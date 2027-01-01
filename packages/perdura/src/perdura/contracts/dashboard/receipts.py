"""Receipt directory and detail over the Work evidence a workspace owns."""

from enum import StrEnum

from perdura.abi.observability import FailedModelCallsView, MeasuredCostView
from perdura.contracts.dashboard.activity import DashboardWorkActivityItem
from perdura.contracts.dashboard.contexts import (
    DashboardContextContinuationView,
    DashboardContextDirectoryView,
    DashboardContextRequestView,
    DashboardContextResultView,
    DashboardContextSummaryView,
    DashboardContextWorkPhase,
    DashboardJobCostBasis,
)
from perdura.contracts.dashboard.inferences import DashboardInferenceSummaryView
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, WorkItemId
from pydantic import BaseModel, ConfigDict, Field


class DashboardReceiptOutcome(StrEnum):
    DELIVERED = "delivered"
    NEEDS_YOU = "needs_you"
    RUNNING = "running"
    WAITING = "waiting"
    NOT_FINISHED = "not_finished"


class _ReceiptView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DashboardReceiptRow(_ReceiptView):
    context_id: ContextId
    work_item_id: WorkItemId
    goal: str
    phase: DashboardContextWorkPhase
    updated_at: OccurredAt | None = None
    version: int = 0
    unseen: bool = False
    unread_message_count: int = Field(default=0, ge=0)
    latest_unread_excerpt: str | None = None
    latest_inference: DashboardInferenceSummaryView | None = None
    cancellation_note: str | None = None
    pending_requests: tuple[DashboardContextRequestView, ...] = ()
    summary: DashboardContextSummaryView
    outcome: DashboardReceiptOutcome
    results: tuple[DashboardContextResultView, ...]


class DashboardReceiptPeriod(_ReceiptView):
    active_seconds: float = Field(ge=0)
    code_run_count: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost: float | None
    cost_basis: DashboardJobCostBasis
    # Provider calls that gave their request no answer; the tokens and the cost
    # above include them.
    failed_calls: FailedModelCallsView = Field(default_factory=FailedModelCallsView)
    # The cost without the calls that reported no usage, and how many those are.
    measured_cost: MeasuredCostView = Field(default_factory=MeasuredCostView)
    unmeasured_call_count: int = Field(default=0, ge=0)
    received_count: int = Field(ge=0)
    answered_count: int = Field(ge=0)
    recorded_days: tuple[float, ...] = ()
    incomplete: bool = False


class DashboardWorkspaceReceipts(_ReceiptView):
    context_id: ContextId
    title: str
    totals: DashboardContextSummaryView
    items: tuple[DashboardReceiptRow, ...]
    unattributed: DashboardContextSummaryView
    unassigned_results: tuple[DashboardContextResultView, ...]
    pending_requests: tuple[DashboardContextRequestView, ...] = ()
    continuation_conditions: tuple[DashboardContextContinuationView, ...] = ()


class DashboardItemReceipt(_ReceiptView):
    workspace_title: str
    item: DashboardReceiptRow
    activity: tuple[DashboardWorkActivityItem, ...]
    code_run_counts: dict[MessageId, int]
    event_fire_counts: dict[MessageId, int] = Field(default_factory=dict)
    stopped_run: DashboardInferenceSummaryView | None
    cancellation_note: str | None
    compatibility: bool


class DashboardHomeWork(_ReceiptView):
    context_id: ContextId
    work_item_id: WorkItemId
    goal: str
    activity: tuple[DashboardWorkActivityItem, ...] = ()
    code_run_counts: dict[MessageId, int] = Field(default_factory=dict)


class DashboardHomeWorkspace(_ReceiptView):
    context_id: ContextId
    updated_at: OccurredAt | None
    totals: DashboardReceiptPeriod
    working: bool
    work: DashboardHomeWork | None
    triggers: tuple[DashboardContextContinuationView, ...]


class DashboardWorkspaceDirectoryView(DashboardContextDirectoryView):
    home: tuple[DashboardHomeWorkspace, ...] = Field(
        default=(), exclude_if=lambda entries: not entries
    )
