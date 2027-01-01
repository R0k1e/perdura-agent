"""Public contracts for listing and revoking per-task sandbox permissions."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.tool.availability import AgentRole
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import BaseModel, ConfigDict


class PublicTaskPermissionItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entry: AlwaysAllowEntry
    granted_at: OccurredAt | None = None


class PublicContextTaskPermissions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    display_name: str
    layer: AgentRole
    parent_context_id: ContextId | None = None
    workspace_context_id: ContextId | None = None
    entries: tuple[PublicTaskPermissionItem, ...] = ()


class PublicTaskPermissionUnavailableContext(BaseModel):
    """An open Context whose task permissions could not be read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    title: str | None = None
    opening: bool = False
    unavailable_context_id: ContextId | None = None
    cause: ContextUnavailableCause | None = None
    failure: ContextOwnerFailure | None = None
    plugins: tuple[str, ...] = ()


class PublicTaskPermissionsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    contexts: tuple[PublicContextTaskPermissions, ...] = ()
    unavailable: tuple[PublicTaskPermissionUnavailableContext, ...] = ()


class RevokeTaskPermissionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entry: AlwaysAllowEntry


class TaskPermissionRevokeReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    entry: AlwaysAllowEntry
    revoked: bool
