"""Typed payload catalog for Context communication Messages."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, Self

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.channel import CommunicationSource
from perdura.abi.plugin.email import EmailDeliveryRoute
from perdura.abi.plugin.gateway import GatewayProfileId
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    MessageAddressing,
    MessageContent,
)
from perdura.primitive.identities import (
    ChannelId,
    DeliveryId,
    EndpointId,
    MessageId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

ENDPOINT_REGISTERED: MessageName = parse_message_name(
    "communication.endpoint_registered"
)
ENDPOINT_REMOVED: MessageName = parse_message_name("communication.endpoint_removed")
CHANNEL_CREATED: MessageName = parse_message_name("communication.channel_created")
CHANNEL_RENAMED: MessageName = parse_message_name("communication.channel_renamed")
CHANNEL_CLOSED: MessageName = parse_message_name("communication.channel_closed")
MEMBER_ADDED: MessageName = parse_message_name("communication.member_added")
MEMBER_REMOVED: MessageName = parse_message_name("communication.member_removed")
READ_CURSOR_ADVANCED: MessageName = parse_message_name(
    "communication.read_cursor_advanced"
)
DELIVERY_REQUESTED: MessageName = parse_message_name("communication.delivery_requested")


class EndpointRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint: CommunicationEndpoint


class EndpointRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint_id: EndpointId


class ChannelCreated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel: ChannelDefinition


class ChannelRenamed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    name: ChannelName = Field(min_length=1)


class ChannelClosed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId


class MemberAdded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId


class MemberRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId


class MessagePosted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    content: MessageContent
    attachments: tuple[ResourceAttachment, ...]
    origin: CommunicationSource | None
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


class ReadCursorAdvanced(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    reader_endpoint_id: EndpointId
    through_message_id: MessageId


@unique
class DeliveryTargetKind(StrEnum):
    IM = "im"
    EMAIL = "email"


@unique
class MessagingDeliveryBindingKind(StrEnum):
    PREPARED_EFFECT = "prepared_effect"
    HOST_CONTROL = "host_control"


class PreparedAccountDeliveryBinding(BaseModel):
    """The already-authorized immutable account of an admitted Agent effect."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[MessagingDeliveryBindingKind.PREPARED_EFFECT] = (
        MessagingDeliveryBindingKind.PREPARED_EFFECT
    )
    account: MessagingAccountPermissionObject


class HostControlDeliveryBinding(BaseModel):
    """A Host control-plane delivery, outside Agent effect authorization."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[MessagingDeliveryBindingKind.HOST_CONTROL] = (
        MessagingDeliveryBindingKind.HOST_CONTROL
    )


MessagingDeliveryBinding = Annotated[
    PreparedAccountDeliveryBinding | HostControlDeliveryBinding,
    Field(discriminator="kind"),
]


class ImDeliveryTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[DeliveryTargetKind.IM]
    provider: str = Field(min_length=1)
    chat_id: str | None
    setup_person: str = ""
    profile_id: GatewayProfileId | None
    profile_owner: IMProfileOwner | None
    binding: MessagingDeliveryBinding

    @model_validator(mode="after")
    def _require_profile_provenance(self) -> Self:
        if bool(self.chat_id) == bool(self.setup_person):
            raise ValueError(
                "An IM delivery names one conversation or one verified setup person"
            )
        if (self.profile_id is None) != (self.profile_owner is None):
            raise ValueError(
                "An IM delivery states both profile identity and actual owner"
            )
        if isinstance(self.binding, PreparedAccountDeliveryBinding) and (
            self.binding.account.owner != self.profile_owner
            or self.binding.account.platform != self.provider
        ):
            raise ValueError(
                "Prepared IM delivery binding disagrees with its transport namespace"
            )
        return self


class EmailDeliveryTarget(BaseModel):
    """One durable email envelope; all recipients share one delivery identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[DeliveryTargetKind.EMAIL]
    account: MessagingAccountPermissionObject
    credential_selection: SecretMaterializationRequest
    route: EmailDeliveryRoute
    subject: str = Field(min_length=1)
    to_endpoint_ids: tuple[EndpointId, ...] = Field(min_length=1)
    cc_endpoint_ids: tuple[EndpointId, ...] = ()
    bcc_endpoint_ids: tuple[EndpointId, ...] = ()
    reply_to_endpoint_ids: tuple[EndpointId, ...] = ()
    html: str = ""
    in_reply_to: str = ""
    references: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _require_account_namespace(self) -> Self:
        if (
            self.credential_selection.account != self.account
            or self.account.owner != self.route.owner
            or self.account.platform != "email"
            or self.account.profile_name != self.route.name
        ):
            raise ValueError("Prepared email delivery binding disagrees with its route")
        return self


ProviderTarget = Annotated[
    ImDeliveryTarget | EmailDeliveryTarget,
    Field(discriminator="kind"),
]


def delivery_provider_name(target: ProviderTarget) -> str:
    if isinstance(target, ImDeliveryTarget):
        return target.provider
    return target.kind.value


_JSON_OBJECT = TypeAdapter(JsonObject)


MESSAGE_POSTED_SCHEMA_VERSION = SchemaVersion(1)
MESSAGE_POSTED_DECODABLE_VERSIONS = frozenset({MESSAGE_POSTED_SCHEMA_VERSION})


def decode_message_posted(
    payload: JsonValue, *, schema_version: SchemaVersion
) -> MessagePosted:
    """Decode current posted-message evidence without historical conversion."""
    if schema_version != MESSAGE_POSTED_SCHEMA_VERSION:
        raise ValueError(f"Posted message revision is unsupported: {schema_version}")
    return MessagePosted.model_validate(payload)


class DeliveryRequested(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    delivery_id: DeliveryId
    message_id: MessageId
    endpoint_id: EndpointId
    provider_target: ProviderTarget


__all__ = [
    "CHANNEL_CLOSED",
    "CHANNEL_CREATED",
    "CHANNEL_RENAMED",
    "DELIVERY_REQUESTED",
    "ENDPOINT_REGISTERED",
    "ENDPOINT_REMOVED",
    "MEMBER_ADDED",
    "MEMBER_REMOVED",
    "MESSAGE_POSTED_DECODABLE_VERSIONS",
    "MESSAGE_POSTED_SCHEMA_VERSION",
    "READ_CURSOR_ADVANCED",
    "ChannelClosed",
    "ChannelCreated",
    "ChannelRenamed",
    "DeliveryRequested",
    "DeliveryTargetKind",
    "EmailDeliveryTarget",
    "EndpointRegistered",
    "EndpointRemoved",
    "ImDeliveryTarget",
    "MemberAdded",
    "MemberRemoved",
    "MessageAddressing",
    "MessagePosted",
    "ProviderTarget",
    "ReadCursorAdvanced",
    "decode_message_posted",
    "delivery_provider_name",
]
