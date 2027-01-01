"""Operator publication and reference projections over canonical Resource versions."""

from perdura.abi.context import ReferenceMode
from perdura.abi.context_reference import ExportedResource
from perdura.primitive.identities import (
    ContextId,
    ExportId,
    InferenceAddress,
    MessageId,
    ResourceId,
)
from pydantic import BaseModel, ConfigDict, Field


class DashboardContextReferenceView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reference_id: MessageId
    owner_context_id: ContextId
    source_context_id: ContextId
    export_id: ExportId
    mode: ReferenceMode
    version: MessageId | None
    label: str = Field(min_length=1)
    origin_context_id: ContextId | None = None
    origin_inference_id: InferenceAddress | None = None


class DashboardContextExportsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    exports: tuple[ExportedResource, ...]
    references: tuple[DashboardContextReferenceView, ...]


class PublishContextExportRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    export_id: ExportId
    resource_id: ResourceId
    expected_version: MessageId | None
    label: str = Field(min_length=1)


class AttachContextReferenceRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source_context_id: ContextId
    export_id: ExportId
    mode: ReferenceMode
    version: MessageId | None
    label: str = Field(min_length=1)
