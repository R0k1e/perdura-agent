"""Opaque canonical log cursor with optional exact Context and Channel scope."""

from __future__ import annotations

from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from typing import NewType

from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InferenceAddress,
    LogPosition,
)
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

MessageLogCursor = NewType("MessageLogCursor", str)
_PREFIX = "ml2."


class _CursorPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    position: int = Field(ge=0)
    context_id: str | None
    channel_id: str | None
    inference_id: str | None = Field(
        validation_alias=AliasChoices("inference_id", "run_id")
    )
    event_index: int | None = Field(default=None, ge=0)


def encode_message_log_cursor(
    position: LogPosition,
    *,
    context_id: ContextId | None = None,
    channel_id: ChannelId | None = None,
    inference_id: InferenceAddress | None = None,
    event_index: int | None = None,
) -> MessageLogCursor:
    payload = _CursorPayload(
        position=int(position),
        context_id=context_id,
        channel_id=channel_id,
        inference_id=inference_id,
        event_index=event_index,
    )
    encoded = (
        urlsafe_b64encode(payload.model_dump_json().encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    return MessageLogCursor(f"{_PREFIX}{encoded}")


def decode_message_log_checkpoint(
    cursor: MessageLogCursor,
    *,
    context_id: ContextId | None = None,
    channel_id: ChannelId | None = None,
    inference_id: InferenceAddress | None = None,
) -> tuple[LogPosition, int | None]:
    raw = str(cursor)
    if not raw.startswith(_PREFIX):
        raise ValueError("Unsupported MessageLog cursor version")
    encoded = raw[len(_PREFIX) :]
    try:
        decoded = b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
        payload = _CursorPayload.model_validate_json(decoded)
    except (ValueError, Base64Error) as error:
        raise ValueError("Malformed MessageLog cursor") from error
    if context_id is not None and payload.context_id != context_id:
        raise ValueError("MessageLog cursor belongs to another Context")
    if channel_id is not None and payload.channel_id != channel_id:
        raise ValueError("MessageLog cursor belongs to another Channel")
    if inference_id is not None and payload.inference_id != inference_id:
        raise ValueError("MessageLog cursor belongs to another Inference")
    return LogPosition(payload.position), payload.event_index


def decode_message_log_cursor(
    cursor: MessageLogCursor,
    *,
    context_id: ContextId | None = None,
    channel_id: ChannelId | None = None,
    inference_id: InferenceAddress | None = None,
) -> LogPosition:
    position, _event_index = decode_message_log_checkpoint(
        cursor, context_id=context_id, channel_id=channel_id, inference_id=inference_id
    )
    return position
