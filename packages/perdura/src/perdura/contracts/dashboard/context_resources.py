"""Live source-owned resource sharing on the operator Dashboard plane."""

from perdura.abi.context_resources import ContextResourceGrant
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field


class DashboardContextResourceGrantsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    revision: int = Field(ge=0)
    read_only: bool
    resource_grants: tuple[ContextResourceGrant, ...]


class ContextResourceGrantsPatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)
    resource_grants: tuple[ContextResourceGrant, ...]
