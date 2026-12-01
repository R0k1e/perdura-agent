"""Explicit grants stated by the Context that owns a resource."""

from enum import StrEnum, unique
from typing import Self

from perdura.abi.execution.workdir import FileAccess
from perdura.primitive.identities import ContextId, ExportId
from pydantic import BaseModel, ConfigDict, model_validator


@unique
class SharedContextResource(StrEnum):
    CONTEXT = "context"
    MEMORY = "memory"
    EXPORT = "export"


@unique
class ResourceAudience(StrEnum):
    CONTEXT = "context"
    ALL_CONTEXTS = "all_contexts"


@unique
class ContextGrantExtent(StrEnum):
    NODE = "node"
    SUBTREE = "subtree"


class ContextResourceGrant(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    resource: SharedContextResource
    audience: ResourceAudience
    grantee_context_id: ContextId | None
    export_id: ExportId | None
    access: FileAccess
    extent: ContextGrantExtent = ContextGrantExtent.NODE

    @model_validator(mode="after")
    def _require_exact_resource_and_audience(self) -> Self:
        if (
            self.resource is not SharedContextResource.CONTEXT
            and self.extent is not ContextGrantExtent.NODE
        ):
            raise ValueError("Memory and export grants apply only to their source node")
        if (self.audience is ResourceAudience.CONTEXT) != (
            self.grantee_context_id is not None
        ):
            raise ValueError("A Context audience requires its exact Context identity")
        if (self.resource is SharedContextResource.EXPORT) != (
            self.export_id is not None
        ):
            raise ValueError("An export grant requires its exact resource identity")
        if (
            self.resource is SharedContextResource.EXPORT
            and self.access is not FileAccess.READ_ONLY
        ):
            raise ValueError("Immutable exports accept read-only grants")
        return self
