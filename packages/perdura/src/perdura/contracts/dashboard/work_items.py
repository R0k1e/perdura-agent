"""Complete WorkItem inspection over Context-owned planning facts."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunRef,
    DashboardCodeRunView,
)
from perdura.contracts.dashboard.contexts import (
    DashboardContextWorkItemView,
    DashboardContextWorkPhase,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InferenceAddress,
    MessageId,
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


class DashboardContextWorkItemDetailView(DashboardContextWorkItemView):
    origin: str
    created_by_inference_id: InferenceAddress | None
    created_from: DashboardCodeRunRef | None
    cancellation_outcome: str | None
    evidence: tuple[DashboardWorkItemRefView, ...]
    # The CodeRuns that served it, by number.
    code_runs: tuple[DashboardCodeRunView, ...]
