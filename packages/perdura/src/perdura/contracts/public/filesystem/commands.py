from __future__ import annotations

from perdura.primitive.identities import ResourceId
from pydantic import BaseModel, ConfigDict


class FileUploadRequest(BaseModel, frozen=True):
    filename: str
    content: bytes
    media_type: str


class ResourceUploadResponse(BaseModel):
    """Public upload result containing only immutable Resource identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    resource_id: ResourceId
    filename: str


__all__ = [
    "FileUploadRequest",
    "ResourceUploadResponse",
]
