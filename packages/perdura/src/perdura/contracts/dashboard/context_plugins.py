"""Context Plugin declarations and exact live or frozen configuration reads."""

from enum import StrEnum
from typing import Self

from perdura.abi.context import ContextRevision
from perdura.abi.json import JsonObject
from perdura.abi.plugin.configuration import PluginConfigEntryRemoval
from perdura.abi.plugin.ownership import PluginBinding
from perdura.contracts.dashboard.plugins import DashboardPluginConfigView
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ContextPluginBindingDecision(StrEnum):
    BIND = "bind"
    RELEASE = "release"
    DISABLE = "disable"


class ContextPluginBindingRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)
    decision: ContextPluginBindingDecision
    version: PluginVersion | None = None

    @model_validator(mode="after")
    def require_exact_bind_version(self) -> Self:
        if (self.decision is ContextPluginBindingDecision.BIND) != (
            self.version is not None
        ):
            raise ValueError(
                "Bind requires an exact version; release and disable do not select one"
            )
        return self


class ContextPluginConfigPatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)
    values: JsonObject
    removals: tuple[PluginConfigEntryRemoval, ...] = ()


class DashboardContextPluginBindingView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    binding: PluginBinding | None
    local_binding: PluginBinding | None
    origin: ContextRevision
    disabled: bool


class DashboardContextPluginListView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: InferenceAddress | None
    revision: int = Field(ge=0)
    lineage: tuple[ContextRevision, ...]
    read_only: bool
    bindings: tuple[DashboardContextPluginBindingView, ...]


class DashboardContextPluginConfigView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: InferenceAddress | None
    revision: int = Field(ge=0)
    lineage: tuple[ContextRevision, ...]
    config: DashboardPluginConfigView
