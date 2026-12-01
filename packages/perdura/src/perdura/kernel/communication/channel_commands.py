"""Communication channel and membership command contracts and decisions."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.communication.command_support import (
    require_seed_count,
    runtime_message,
    validated_batch,
    validated_state,
    validated_value,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    CHANNEL_RENAMED,
    MEMBER_ADDED,
    MEMBER_REMOVED,
    ChannelClosed,
    ChannelCreated,
    ChannelRenamed,
    MemberAdded,
    MemberRemoved,
)
from perdura.kernel.communication.models import ChannelDefinition, ChannelName
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    EndpointId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

CREATE_CHANNEL = CommandName("communication.create_channel")
RENAME_CHANNEL = CommandName("communication.rename_channel")
CLOSE_CHANNEL = CommandName("communication.close_channel")
ADD_MEMBER = CommandName("communication.add_member")
REMOVE_MEMBER = CommandName("communication.remove_member")


class CreateChannel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel: ChannelDefinition
    message_id: MessageId
    occurred_at: OccurredAt


class RenameChannel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    name: ChannelName
    message_id: MessageId
    occurred_at: OccurredAt


class CloseChannel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    message_id: MessageId
    membership_message_ids: tuple[MessageId, ...]
    occurred_at: OccurredAt


class AddChannelMember(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveChannelMember(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId
    message_id: MessageId
    occurred_at: OccurredAt


class RenameChannelFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    name: ChannelName


def project_rename_channel_fingerprint(data: BaseModel) -> BaseModel:
    command = validated_value(data, RenameChannel)
    return RenameChannelFingerprint(channel_id=command.channel_id, name=command.name)


def decide_create_channel(
    command: CreateChannel,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, CreateChannel)
    validated_communication = validated_state(state)
    message = runtime_message(
        message_id=validated_command.message_id,
        name=CHANNEL_CREATED,
        occurred_at=validated_command.occurred_at,
        payload=ChannelCreated(channel=validated_command.channel),
    )
    reduce_communication(validated_communication, message)
    return (message,)


def decide_rename_channel(
    command: RenameChannel,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, RenameChannel)
    validated_communication = validated_state(state)
    channel = validated_communication.channel(validated_command.channel_id)
    if not channel.is_open:
        raise ValueError(
            "decide_rename_channel: channel must be open; "
            f"channel_id={validated_command.channel_id!r}"
        )
    message = runtime_message(
        message_id=validated_command.message_id,
        name=CHANNEL_RENAMED,
        occurred_at=validated_command.occurred_at,
        payload=ChannelRenamed(
            channel_id=validated_command.channel_id,
            name=validated_command.name,
        ),
    )
    reduce_communication(validated_communication, message)
    return (message,)


def decide_close_channel(
    command: CloseChannel,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, CloseChannel)
    validated_communication = validated_state(state)
    channel = validated_communication.channel(validated_command.channel_id)
    if not channel.is_open:
        raise ValueError(
            "decide_close_channel: channel must be open; "
            f"channel_id={validated_command.channel_id!r}"
        )
    memberships = tuple(
        item
        for item in validated_communication.memberships
        if item.channel_id == validated_command.channel_id
    )
    require_seed_count(
        location="decide_close_channel",
        expected=len(memberships),
        message_ids=validated_command.membership_message_ids,
    )
    removals = tuple(
        runtime_message(
            message_id=message_id,
            name=MEMBER_REMOVED,
            occurred_at=validated_command.occurred_at,
            payload=MemberRemoved(
                channel_id=validated_command.channel_id,
                endpoint_id=membership.endpoint_id,
            ),
        )
        for membership, message_id in zip(
            memberships,
            validated_command.membership_message_ids,
            strict=True,
        )
    )
    closed = runtime_message(
        message_id=validated_command.message_id,
        name=CHANNEL_CLOSED,
        occurred_at=validated_command.occurred_at,
        payload=ChannelClosed(channel_id=validated_command.channel_id),
    )
    return validated_batch(validated_communication, (*removals, closed))


def decide_add_member(
    command: AddChannelMember,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, AddChannelMember)
    validated_communication = validated_state(state)
    message = runtime_message(
        message_id=validated_command.message_id,
        name=MEMBER_ADDED,
        occurred_at=validated_command.occurred_at,
        payload=MemberAdded(
            channel_id=validated_command.channel_id,
            endpoint_id=validated_command.endpoint_id,
        ),
    )
    reduce_communication(validated_communication, message)
    return (message,)


def decide_remove_member(
    command: RemoveChannelMember,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, RemoveChannelMember)
    validated_communication = validated_state(state)
    message = runtime_message(
        message_id=validated_command.message_id,
        name=MEMBER_REMOVED,
        occurred_at=validated_command.occurred_at,
        payload=MemberRemoved(
            channel_id=validated_command.channel_id,
            endpoint_id=validated_command.endpoint_id,
        ),
    )
    reduce_communication(validated_communication, message)
    return (message,)
