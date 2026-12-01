"""Media references retained by the mailbox and observation projections."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.notice.message_transform import (
    AgentContentBlockKind,
    MediaRefBlock,
)
from pydantic import BaseModel, ConfigDict


class PromptContentSegment(BaseModel):
    """One mailbox or observation item's text plus any adjacent media."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = ""
    media: tuple[MediaRefBlock, ...] = ()


def content_segment_media(
    segments: tuple[PromptContentSegment, ...],
) -> tuple[MediaRefBlock, ...]:
    """The media carried by the exact ordered rendered items."""

    return tuple(block for segment in segments for block in segment.media)


def require_media_segments(
    segments: tuple[PromptContentSegment, ...], media: tuple[MediaRefBlock, ...]
) -> tuple[MediaRefBlock, ...]:
    recorded_media = content_segment_media(segments)
    if recorded_media != media:
        raise ValueError("media requires matching recorded item segments")
    return recorded_media


def interleaved_user_content(
    prefix: str,
    mailbox_segments: tuple[PromptContentSegment, ...],
    observation_segments: tuple[PromptContentSegment, ...],
    *,
    text: str,
    media: tuple[MediaRefBlock, ...],
) -> str | tuple[JsonObject, ...]:
    """Emit exact plain text or the recorded [text][media] item ordering."""

    segments = (*mailbox_segments, *observation_segments)
    require_media_segments(segments, media)
    if not media:
        return text
    blocks: list[JsonObject] = []
    _append_text_block(blocks, prefix)
    for segment in segments:
        _append_text_block(blocks, segment.text)
        blocks.extend(block.model_dump(mode="json") for block in segment.media)
    return tuple(blocks)


def _append_text_block(blocks: list[JsonObject], text: str) -> None:
    if text:
        blocks.append({"type": AgentContentBlockKind.TEXT, "text": text})


__all__ = [
    "PromptContentSegment",
    "content_segment_media",
    "interleaved_user_content",
    "require_media_segments",
]
