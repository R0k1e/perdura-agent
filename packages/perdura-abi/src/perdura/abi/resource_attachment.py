"""Named immutable resource references carried by canonical Messages."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.primitive.identities import ContextId, ResourceId
from pydantic import BaseModel, ConfigDict, Field


class ResourceAttachment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    resource_id: ResourceId
    name: str = Field(min_length=1)


@unique
class ResourceLocationRoot(StrEnum):
    WORKSPACE = "workspace"
    USER = "user"
    AGENT = "agent"


class ResourceLocation(BaseModel):
    """Where a resource's bytes were read from, relative to one Files root."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    root: ResourceLocationRoot
    path: str = Field(min_length=1)


class SubmittedResource(ResourceAttachment):
    """A result's immutable resource and the location it was submitted from."""

    location: ResourceLocation | None = None
