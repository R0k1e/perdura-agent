"""Communication endpoint command contracts and decisions."""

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
    ENDPOINT_REGISTERED,
    ENDPOINT_REMOVED,
    MEMBER_REMOVED,
    EndpointRegistered,
    EndpointRemoved,
    MemberRemoved,
)
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.primitive.identities import CommandName, EndpointId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict

REGISTER_ENDPOINT = CommandName("communication.register_endpoint")
REMOVE_ENDPOINT = CommandName("communication.remove_endpoint")


class RegisterEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint: CommunicationEndpoint
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint_id: EndpointId
    message_id: MessageId
    membership_message_ids: tuple[MessageId, ...]
    occurred_at: OccurredAt


def decide_register_endpoint(
    command: RegisterEndpoint,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, RegisterEndpoint)
    validated_communication = validated_state(state)
    message = runtime_message(
        message_id=validated_command.message_id,
        name=ENDPOINT_REGISTERED,
        occurred_at=validated_command.occurred_at,
        payload=EndpointRegistered(endpoint=validated_command.endpoint),
    )
    reduce_communication(validated_communication, message)
    return (message,)


def decide_remove_endpoint(
    command: RemoveEndpoint,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, RemoveEndpoint)
    validated_communication = validated_state(state)
    validated_communication.endpoint(validated_command.endpoint_id)
    memberships = tuple(
        item
        for item in validated_communication.memberships
        if item.endpoint_id == validated_command.endpoint_id
    )
    require_seed_count(
        location="decide_remove_endpoint",
        expected=len(memberships),
        message_ids=validated_command.membership_message_ids,
    )
    removals = tuple(
        runtime_message(
            message_id=message_id,
            name=MEMBER_REMOVED,
            occurred_at=validated_command.occurred_at,
            payload=MemberRemoved(
                channel_id=membership.channel_id,
                endpoint_id=validated_command.endpoint_id,
            ),
        )
        for membership, message_id in zip(
            memberships,
            validated_command.membership_message_ids,
            strict=True,
        )
    )
    removed = runtime_message(
        message_id=validated_command.message_id,
        name=ENDPOINT_REMOVED,
        occurred_at=validated_command.occurred_at,
        payload=EndpointRemoved(endpoint_id=validated_command.endpoint_id),
    )
    return validated_batch(validated_communication, (*removals, removed))
