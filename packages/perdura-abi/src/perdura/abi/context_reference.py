"""Shallow resource links whose reads retain source authorization."""

from __future__ import annotations

from typing import Self

from perdura.abi.context import ReferenceMode
from perdura.primitive.identities import (
    ContextId,
    ExportId,
    MessageId,
    ResourceId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ContextReferenceView(BaseModel):
    """An authorized resource link with Context-level creation provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference_id: MessageId
    owner_context_id: ContextId
    source_context_id: ContextId
    export_id: ExportId
    mode: ReferenceMode
    version: MessageId | None
    label: str = Field(min_length=1)
    origin_context_id: ContextId | None = None


class ReferenceRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reference_id: MessageId
    owner_context_id: ContextId
    source_context_id: ContextId
    export_id: ExportId
    mode: ReferenceMode
    version: MessageId | None
    label: str = Field(min_length=1)
    origin_context_id: ContextId | None = None
    origin_run_id: RunId | None = None

    @model_validator(mode="after")
    def _require_version_semantics(self) -> Self:
        if (self.origin_context_id is None) != (self.origin_run_id is None):
            raise ValueError(
                "Reference creation provenance requires its actual Context/Run pair"
            )
        if (self.mode is ReferenceMode.PINNED) != (self.version is not None):
            raise ValueError(
                "A pinned reference requires a version; a live reference carries none"
            )
        return self


class ExportedResource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    export_id: ExportId
    resource_id: ResourceId
    version: MessageId
    content_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    label: str = Field(min_length=1)


class ResolvedReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: ReferenceRecord
    export: ExportedResource

    @model_validator(mode="after")
    def _require_exact_source(self) -> Self:
        if (
            self.reference.source_context_id != self.export.context_id
            or self.reference.export_id != self.export.export_id
        ):
            raise ValueError("A resolved reference must name its authorized source")
        if (
            self.reference.version is not None
            and self.reference.version != self.export.version
        ):
            raise ValueError("A pinned reference must resolve its exact version")
        return self
