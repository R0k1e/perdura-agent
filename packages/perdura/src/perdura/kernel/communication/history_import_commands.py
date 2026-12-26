"""Atomic bootstrap import of external conversation history."""

from __future__ import annotations

from perdura.abi.plugin.endpoint import (
    ImportedSpeakerRole,
)
from perdura.kernel.communication.models import UnreachedAuthor
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

IMPORT_CHANNEL_HISTORY = CommandName("communication.import_channel_history")
_FACT_PREFIX_COUNT = 4


def import_history_message_ids(
    command_id: CommandId, count: int
) -> tuple[MessageId, ...]:
    if count < 1:
        raise ValueError("History import requires at least one message")
    return tuple(
        derive_message_id(command_id, index)
        for index in range(_FACT_PREFIX_COUNT + count)
    )


IMPORTED_SPEAKER_NAMES = {
    ImportedSpeakerRole.USER: "Imported User",
    ImportedSpeakerRole.ASSISTANT: "Imported Assistant",
}


def imported_author(role: ImportedSpeakerRole, conversation: str) -> UnreachedAuthor:
    """The speaker of an imported conversation, who is nowhere to be reached."""

    return UnreachedAuthor(
        name=f"{IMPORTED_SPEAKER_NAMES[role]} of the imported conversation "
        f"{conversation}",
        way=None,
    )


class ImportedHistoryMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: ImportedSpeakerRole
    content: str = Field(min_length=1)


class ImportChannelHistory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    source: str = Field(min_length=1)
    conversation: str = Field(min_length=1)
    messages: tuple[ImportedHistoryMessage, ...] = Field(min_length=1)
    fact_message_ids: tuple[MessageId, ...]
    occurred_at: OccurredAt

    @model_validator(mode="after")
    def _require_fact_message_ids(self) -> ImportChannelHistory:
        expected = _FACT_PREFIX_COUNT + len(self.messages)
        if (
            len(self.fact_message_ids) != expected
            or len(frozenset(self.fact_message_ids)) != expected
        ):
            raise ValueError(
                "ImportChannelHistory.fact_message_ids requires one unique id per "
                f"emitted fact; expected={expected} "
                f"actual={len(self.fact_message_ids)}"
            )
        return self


__all__ = [
    "IMPORTED_SPEAKER_NAMES",
    "IMPORT_CHANNEL_HISTORY",
    "ImportChannelHistory",
    "ImportedHistoryMessage",
    "imported_author",
]
