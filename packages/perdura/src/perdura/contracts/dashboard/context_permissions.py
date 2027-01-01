"""Local permission declarations beside every effective Context ancestor."""

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.permission import (
    PermissionConfiguration,
    PermissionObject,
    PermissionRulesDraft,
)
from perdura.contracts.public.context_list import PublicUnavailableContext
from perdura.primitive.identities import ContextId, InferenceAddress
from pydantic import BaseModel, ConfigDict, Field


class DashboardContextPermissionScopeView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    origin: ContextRevision
    permissions: PermissionConfiguration


class DashboardContextPermissionsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: InferenceAddress | None
    revision: int = Field(ge=0)
    read_only: bool
    lineage: tuple[ContextRevision, ...]
    local_permissions: PermissionConfiguration
    effective_scopes: tuple[DashboardContextPermissionScopeView, ...]


class DashboardPermissionObjectCatalogView(BaseModel):
    """Known canonical targets, not an exhaustive inventory of possible objects."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    revision: int = Field(ge=0)
    objects: tuple[PermissionObject, ...]
    # Each is still in `objects`; its channels and Plugins are not known now, and
    # no permission that names one of them was taken back.
    unavailable: tuple[PublicUnavailableContext, ...] = Field(
        default=(), exclude_if=lambda contexts: not contexts
    )


class ContextPermissionsPatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)
    permissions: PermissionRulesDraft
