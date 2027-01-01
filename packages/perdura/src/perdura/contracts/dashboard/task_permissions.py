"""Dashboard contracts for listing and revoking per-task sandbox permissions."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.tool.availability import AgentRole
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import BaseModel, ConfigDict


class DashboardTaskPermissionItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entry: AlwaysAllowEntry
    granted_at: OccurredAt | None = None


class DashboardContextTaskPermissions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    display_name: str
    layer: AgentRole
    parent_context_id: ContextId | None = None
    workspace_context_id: ContextId | None = None
    entries: tuple[DashboardTaskPermissionItem, ...] = ()


class DashboardTaskPermissionUnavailableContext(BaseModel):
    """An open Context whose task permissions could not be read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    title: str | None = None
    opening: bool = False
    unavailable_context_id: ContextId | None = None
    cause: ContextUnavailableCause | None = None
    failure: ContextOwnerFailure | None = None
    plugins: tuple[str, ...] = ()


class DashboardTaskPermissionsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    contexts: tuple[DashboardContextTaskPermissions, ...] = ()
    unavailable: tuple[DashboardTaskPermissionUnavailableContext, ...] = ()


class DashboardRevokeTaskPermissionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entry: AlwaysAllowEntry


class DashboardTaskPermissionRevokeReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    entry: AlwaysAllowEntry
    revoked: bool
