"""Complete WorkItem inspection over Context-owned planning facts."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.contexts import (
    DashboardContextWorkItemView,
    DashboardContextWorkPhase,
)
from perdura.contracts.dashboard.steps import (
    DashboardToolCallView,
    DashboardWorkTransitionKind,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict


class _WorkView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DashboardPersonalDelegationView(_WorkView):
    request_message_id: MessageId
    workspace_id: ContextId
    work_item_id: WorkItemId
    goal: str
    phase: DashboardContextWorkPhase


class DashboardWorkItemRefView(_WorkView):
    ref: str
    channel_id: ChannelId | None
    message_id: MessageId | None = None
    handle_type: str | None = None
    handle_identity: JsonObject | None = None
    sender: str | None = None
    preview: str | None = None


class DashboardWorkItemStepActivityView(_WorkView):
    """One Step a Work Item took part in.

    The two Step fields have one job each and never stand in for one another.
    ``step_id`` names which Step to
    open; it is an opaque identity, so nothing orders by it, compares it, or
    renders it. ``step_seq`` is that Step's number in its Context
    and is the sole authority every Work surface orders and names a Step by.
    Membership comes from the WorkItem's recorded activity Step identities;
    action summaries may be empty for operator-authored facts.
    """

    context_id: ContextId
    run_id: RunId
    step_id: StepId
    step_seq: int
    transitions: tuple[DashboardWorkTransitionKind, ...] = ()
    attributed_tool_calls: tuple[DashboardToolCallView, ...] = ()
    canonical_code: str | None = None


class DashboardContextWorkItemDetailView(DashboardContextWorkItemView):
    origin: str
    created_by_run_id: RunId | None
    created_from_step_id: StepId | None
    cancellation_outcome: str | None
    evidence: tuple[DashboardWorkItemRefView, ...]
    activity_steps: tuple[DashboardWorkItemStepActivityView, ...]
