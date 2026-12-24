"""Communication message-posting command contracts and decision."""

from __future__ import annotations

from typing import Protocol

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import CommunicationSource
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.command_support import (
    runtime_message,
    validated_batch,
    validated_state,
    validated_value,
)
from perdura.kernel.communication.messages import (
    DELIVERY_REQUESTED,
    DeliveryRequested,
    MessagePosted,
    ProviderTarget,
)
from perdura.kernel.communication.models import MessageAddressing, MessageContent
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.resource.models import ResourceState
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field

POST_MESSAGE = CommandName("communication.post_message")


class DirectDeliveryTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint_id: EndpointId
    provider_target: ProviderTarget


class PostCommunicationMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    content: MessageContent
    attachments: tuple[ResourceAttachment, ...]
    message_id: MessageId
    occurred_at: OccurredAt
    reply_to: MessageId | None
    origin: CommunicationSource | None
    delivery_targets: tuple[DirectDeliveryTarget, ...] = ()
    caused_by: MessageId | None = None
    addressing: MessageAddressing = MessageAddressing.DIRECTED
    alert: bool = False
    # The CodeRun that posted it; absent for every other author.
    code_run_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What a parent's narrower work lets the child do for it.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    receiving_run_id: RunId | None = None
    expected_members: tuple[EndpointId, ...] | None = None


class PostCommunicationMessageFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    content: MessageContent
    attachments: tuple[ResourceAttachment, ...]
    reply_to: MessageId | None
    origin: CommunicationSource | None
    delivery_targets: tuple[DirectDeliveryTarget, ...]
    caused_by: MessageId | None = None
    addressing: MessageAddressing = MessageAddressing.DIRECTED
    alert: bool = False
    # The CodeRun that posted it; absent for every other author.
    code_run_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What a parent's narrower work lets the child do for it.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    receiving_run_id: RunId | None = None
    expected_members: tuple[EndpointId, ...] | None = None


class DeliveryRequestDraft(BaseModel):
    """Pure delivery obligation planned beside, but not instead of, one Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    fact_message_id: MessageId
    delivery_id: DeliveryId
    endpoint_id: EndpointId
    provider_target: ProviderTarget


class ResourceAuthorizationValidator(Protocol):
    """Injected Job-resource authority; communication does not own resources."""

    def __call__(
        self,
        sender_endpoint_id: EndpointId,
        resource_ids: tuple[ResourceId, ...],
        resources: ResourceState,
    ) -> None: ...


class DeliveryRequestPlanner(Protocol):
    """Pure adapter-free delivery-obligation planning seam."""

    def __call__(
        self,
        command: PostCommunicationMessage,
        state: CommunicationState,
    ) -> tuple[DeliveryRequestDraft, ...]: ...


def project_post_message_fingerprint(data: BaseModel) -> BaseModel:
    command = validated_value(data, PostCommunicationMessage)
    return PostCommunicationMessageFingerprint(
        channel_id=command.channel_id,
        sender_endpoint_id=command.sender_endpoint_id,
        content=command.content,
        attachments=command.attachments,
        reply_to=command.reply_to,
        origin=command.origin,
        delivery_targets=command.delivery_targets,
        caused_by=command.caused_by,
        addressing=command.addressing,
        alert=command.alert,
        code_run_id=command.code_run_id,
        request_flags=command.request_flags,
        receiving_run_id=command.receiving_run_id,
        expected_members=command.expected_members,
    )


def decide_post_message(
    command: PostCommunicationMessage,
    state: CommunicationState,
    *,
    resources: ResourceState,
    resource_validator: ResourceAuthorizationValidator,
    delivery_planner: DeliveryRequestPlanner,
) -> tuple[Message, ...]:
    validated_command = validated_value(command, PostCommunicationMessage)
    validated_communication = validated_state(state)
    if validated_command.expected_members is not None:
        current_members = tuple(
            sorted(
                item.endpoint_id
                for item in validated_communication.memberships
                if item.channel_id == validated_command.channel_id
            )
        )
        if current_members != validated_command.expected_members:
            raise ValueError(
                "Prepared Channel membership changed before message commit"
            )
    posted = Message(
        meta=MessageMeta(
            id=validated_command.message_id,
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=validated_command.sender_endpoint_id,
            ),
            at=validated_command.occurred_at,
            reply_to=validated_command.reply_to,
            caused_by=validated_command.caused_by,
        ),
        data=MessagePosted(
            channel_id=validated_command.channel_id,
            sender_endpoint_id=validated_command.sender_endpoint_id,
            content=validated_command.content,
            attachments=validated_command.attachments,
            origin=validated_command.origin,
            addressing=validated_command.addressing,
            alert=validated_command.alert,
            code_run_id=validated_command.code_run_id,
            request_flags=validated_command.request_flags,
        ),
    )
    reduced = reduce_communication(validated_communication, posted)
    resource_ids = tuple(
        attachment.resource_id for attachment in validated_command.attachments
    )
    resource_validator(
        validated_command.sender_endpoint_id,
        resource_ids,
        resources,
    )
    drafts = delivery_planner(validated_command, validated_communication)
    if len({draft.delivery_id for draft in drafts}) != len(drafts):
        raise ValueError(
            "decide_post_message: delivery planner returned duplicate DeliveryId; "
            f"message_id={validated_command.message_id!r} "
            f"delivery_count={len(drafts)}"
        )
    for draft in drafts:
        validated_communication.endpoint(draft.endpoint_id)
    delivery_messages = tuple(
        runtime_message(
            message_id=draft.fact_message_id,
            name=DELIVERY_REQUESTED,
            occurred_at=validated_command.occurred_at,
            payload=DeliveryRequested(
                delivery_id=draft.delivery_id,
                message_id=validated_command.message_id,
                endpoint_id=draft.endpoint_id,
                provider_target=draft.provider_target,
            ),
            caused_by=validated_command.message_id,
        )
        for draft in drafts
    )
    validated_batch(reduced, delivery_messages)
    return (posted, *delivery_messages)
