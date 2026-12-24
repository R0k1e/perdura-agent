"""Complete WorkItem inspection over Context-owned planning facts."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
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


class DashboardDelegationUnavailable(_WorkView):
    """Why the Workspace a delegation went to cannot be read now."""

    # The Context whose owner cannot serve: the Workspace or an ancestor.
    context_id: ContextId
    # None when its owner is excluded without a recorded cause, as during
    # deletion or shutdown.
    cause: ContextUnavailableCause | None
    failure: ContextOwnerFailure | None
    plugins: tuple[str, ...]


class DashboardPersonalDelegationView(_WorkView):
    request_message_id: MessageId
    workspace_id: ContextId
    work_item_id: WorkItemId
    # The WorkItem goal; while the Workspace cannot be read, the task as
    # Personal sent it.
    goal: str
    # None while the Workspace cannot be read and Personal has received no
    # end for the delegation: only the Workspace knows its phase.
    phase: DashboardContextWorkPhase | None
    unavailable: DashboardDelegationUnavailable | None = None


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
