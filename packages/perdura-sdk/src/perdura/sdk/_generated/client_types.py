"""Generated client-only SDK transport types. Do not edit by hand."""

from __future__ import annotations

from typing import Annotated, NewType

from pydantic import BaseModel, ConfigDict, StringConstraints

_IdempotencyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]

ChannelId = NewType("ChannelId", str)
IdempotencyKey = NewType("IdempotencyKey", _IdempotencyText)
MessageLogCursor = NewType("MessageLogCursor", str)
RequestId = NewType("RequestId", str)


class ClientCallOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", defer_build=True)

    request_id: RequestId
    idempotency_key: IdempotencyKey | None = None


class FileUploadRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", defer_build=True)

    filename: str
    content: bytes
    media_type: str


class FileContent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", defer_build=True)

    content: bytes
    media_type: str
