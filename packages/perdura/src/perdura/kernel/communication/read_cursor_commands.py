"""Communication read-cursor command contracts and decisions."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.communication.command_support import (
    runtime_message,
    validated_state,
    validated_value,
)
from perdura.kernel.communication.messages import (
    READ_CURSOR_ADVANCED,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    effective_channel_read_cursor_target,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    EndpointId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

ADVANCE_READ_CURSOR = CommandName("communication.advance_read_cursor")


class AdvanceChannelReadCursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    reader_endpoint_id: EndpointId
    through_message_id: MessageId
    message_id: MessageId
    occurred_at: OccurredAt


class AdvanceChannelReadCursorFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    reader_endpoint_id: EndpointId
    through_message_id: MessageId


def project_channel_cursor_fingerprint(data: BaseModel) -> BaseModel:
    command = validated_value(data, AdvanceChannelReadCursor)
    return AdvanceChannelReadCursorFingerprint(
        channel_id=command.channel_id,
        reader_endpoint_id=command.reader_endpoint_id,
        through_message_id=command.through_message_id,
    )


def decide_advance_channel_read_cursor(
    command: AdvanceChannelReadCursor,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, AdvanceChannelReadCursor)
    validated_communication = validated_state(state)
    effective_target_id = effective_channel_read_cursor_target(
        validated_communication,
        validated_command.channel_id,
        validated_command.reader_endpoint_id,
        validated_command.through_message_id,
    )
    message = runtime_message(
        message_id=validated_command.message_id,
        name=READ_CURSOR_ADVANCED,
        occurred_at=validated_command.occurred_at,
        payload=ReadCursorAdvanced(
            channel_id=validated_command.channel_id,
            reader_endpoint_id=validated_command.reader_endpoint_id,
            through_message_id=effective_target_id,
        ),
    )
    return (message,)
