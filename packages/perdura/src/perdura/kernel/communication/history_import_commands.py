"""Atomic bootstrap import of external conversation history."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    ImportedSpeakerRole,
    imported_speaker_endpoint_id,
)
from perdura.kernel.communication.channel_commands import (
    AddChannelMember,
    decide_add_member,
)
from perdura.kernel.communication.command_support import (
    validated_batch,
    validated_state,
    validated_value,
)
from perdura.kernel.communication.endpoint_commands import (
    RegisterEndpoint,
    decide_register_endpoint,
)
from perdura.kernel.communication.message_commands import (
    DeliveryRequestDraft,
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImportedEndpointDescriptor,
    MessageAddressing,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.policy import (
    validate_registered_context_resources,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.resource.models import ResourceScope, ResourceState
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


def _no_provider_deliveries(
    command: PostCommunicationMessage,
    state: CommunicationState,
) -> tuple[DeliveryRequestDraft, ...]:
    del command, state
    return ()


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


class ImportChannelHistoryFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    source: str
    conversation: str
    messages: tuple[ImportedHistoryMessage, ...]


def project_import_channel_history_fingerprint(data: BaseModel) -> BaseModel:
    command = validated_value(data, ImportChannelHistory)
    return ImportChannelHistoryFingerprint(
        channel_id=command.channel_id,
        source=command.source,
        conversation=command.conversation,
        messages=command.messages,
    )


def decide_import_channel_history(
    command: ImportChannelHistory,
    state: CommunicationState,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, ImportChannelHistory)
    reduced = validated_state(state)
    reduced.channel(validated_command.channel_id)
    roles = (ImportedSpeakerRole.USER, ImportedSpeakerRole.ASSISTANT)
    endpoints = tuple(
        CommunicationEndpoint(
            endpoint_id=imported_speaker_endpoint_id(
                validated_command.source,
                validated_command.conversation,
                role,
            ),
            descriptor=ImportedEndpointDescriptor(
                kind=EndpointKind.IMPORTED,
                source=validated_command.source,
                conversation=validated_command.conversation,
                role=role,
                name=(
                    "Imported User"
                    if role is ImportedSpeakerRole.USER
                    else "Imported Assistant"
                ),
            ),
        )
        for role in roles
    )
    emitted: list[Message] = []
    for index, endpoint in enumerate(endpoints):
        fact = decide_register_endpoint(
            RegisterEndpoint(
                endpoint=endpoint,
                message_id=validated_command.fact_message_ids[index],
                occurred_at=validated_command.occurred_at,
            ),
            reduced,
        )[0]
        emitted.append(fact)
        reduced = reduce_communication(reduced, fact)
    for index, endpoint in enumerate(endpoints, start=2):
        fact = decide_add_member(
            AddChannelMember(
                channel_id=validated_command.channel_id,
                endpoint_id=endpoint.endpoint_id,
                message_id=validated_command.fact_message_ids[index],
                occurred_at=validated_command.occurred_at,
            ),
            reduced,
        )[0]
        emitted.append(fact)
        reduced = reduce_communication(reduced, fact)
    endpoint_by_role = dict(zip(roles, endpoints, strict=True))
    empty_resources = ResourceState(scope=ResourceScope.CONTEXT)
    for index, item in enumerate(validated_command.messages, start=_FACT_PREFIX_COUNT):
        batch = decide_post_message(
            PostCommunicationMessage(
                channel_id=validated_command.channel_id,
                sender_endpoint_id=endpoint_by_role[item.role].endpoint_id,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text=item.content,
                ),
                attachments=(),
                message_id=validated_command.fact_message_ids[index],
                occurred_at=validated_command.occurred_at,
                reply_to=None,
                origin=None,
                addressing=MessageAddressing.AMBIENT,
            ),
            reduced,
            resources=empty_resources,
            resource_validator=validate_registered_context_resources,
            delivery_planner=_no_provider_deliveries,
        )
        if len(batch) != 1:
            raise ValueError(
                "decide_import_channel_history: ambient import must not create "
                f"provider deliveries; role={item.role.value!r}"
            )
        emitted.extend(batch)
        reduced = reduce_communication(reduced, batch[0])
    return validated_batch(validated_state(state), tuple(emitted))


__all__ = [
    "IMPORT_CHANNEL_HISTORY",
    "ImportChannelHistory",
    "ImportChannelHistoryFingerprint",
    "ImportedHistoryMessage",
    "decide_import_channel_history",
    "project_import_channel_history_fingerprint",
]
