"""Immutable communication values and the closed message-content contract."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, NewType, Self

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageAuthority,
    MessageSourceKind,
)
from perdura.abi.plugin.channel import CommunicationSource
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    ImportedSpeakerRole,
    im_setup_person_endpoint_id,
    parse_endpoint_id,
)
from perdura.abi.plugin.gateway import GatewayProfileId
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    InteractionRequest,
    InteractionResponse,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionDisclosure,
    PermissionDisclosureContext,
    is_person_answered_object,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SubscriptionId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

_ChannelNameText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]
ChannelName = NewType("ChannelName", _ChannelNameText)


@unique
class MessageContentKind(StrEnum):
    TEXT = "text"
    MEDIA = "media"
    INTERACTION_REQUEST = "interaction_request"
    INTERACTION_RESPONSE = "interaction_response"


class TextMessageContent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageContentKind.TEXT]
    text: str = Field(min_length=1)


class MediaMessageContent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageContentKind.MEDIA]
    caption: str
    media_type: str = Field(min_length=1)


class InteractionRequestContent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageContentKind.INTERACTION_REQUEST]
    context_id: ContextId
    # The Run that asks; None for a card a subscription's refusal raised, which
    # belongs to the subscription, and for a card a CodeRun asked, which
    # belongs to its Context.
    run_id: RunId | None
    request: InteractionRequest
    permission_disclosure: PermissionDisclosureContext = Field(
        default_factory=PermissionDisclosureContext
    )
    subscription_id: SubscriptionId | None = None
    # The call of code in flight that waits on this card. A call that has not
    # entered its effect names its cards in its own authorization note, which
    # is pre-effect evidence; a call whose effect has begun, such as a spawned
    # command, is named here instead.
    in_flight_operation_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def from_code(self) -> bool:
        """Whether a call of code asked, for itself or through ``request_approval``."""

        return self.run_id is None and self.subscription_id is None

    @property
    def answered_each_time(self) -> bool:
        """Whether the code that asked uses this approval once and leaves no rule."""

        return (
            self.from_code
            and isinstance(self.request, ApprovalRequest)
            and any(
                is_person_answered_object(requirement.object)
                for permission in self.request.permissions
                for requirement in permission.requirements
            )
        )

    @model_validator(mode="after")
    def _require_approval_disclosure(self) -> InteractionRequestContent:
        if self.run_id is not None and self.subscription_id is not None:
            raise ValueError(
                "An interaction request belongs to one Run, one subscription or "
                "its Context"
            )
        if (
            self.from_code
            and isinstance(self.request, ApprovalRequest)
            and len(
                {
                    is_person_answered_object(requirement.object)
                    for permission in self.request.permissions
                    for requirement in permission.requirements
                }
            )
            > 1
        ):
            raise ValueError(
                "A folder, a deletion or an instance change is asked on its own card"
            )
        if self.subscription_id is not None and not isinstance(
            self.request, ApprovalRequest
        ):
            raise ValueError("A subscription raises only approval requests")
        if self.in_flight_operation_id is not None and not (
            self.run_id is None and isinstance(self.request, ApprovalRequest)
        ):
            raise ValueError("Only a call of code waits on an approval in flight")
        if (
            self.permission_disclosure.kind is PermissionDisclosure.MODEL_CONFIGURATION
            and not isinstance(self.request, ApprovalRequest)
        ):
            raise ValueError("Private model disclosure requires an approval request")
        return self


class InteractionResponseContent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageContentKind.INTERACTION_RESPONSE]
    response: InteractionResponse
    # The Host answered from the person's saved rules or access level.
    answered_by_policy: bool = False


MessageContent = Annotated[
    TextMessageContent
    | MediaMessageContent
    | InteractionRequestContent
    | InteractionResponseContent,
    Field(discriminator="kind"),
]


class ContextEndpointDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EndpointKind.CONTEXT]
    context_id: ContextId
    display_name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    driver: LlmDriverSpec


class ImEndpointDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EndpointKind.IM]
    platform: str = Field(min_length=1)
    connection: str = Field(min_length=1)
    session: str | None
    name: str = Field(min_length=1)
    owner_context_id: ContextId | None
    profile_id: GatewayProfileId | None
    profile_owner: IMProfileOwner | None
    setup_person: str = ""
    setup_account: MessagingAccountPermissionObject | None = None

    @model_validator(mode="after")
    def _require_profile_provenance(self) -> Self:
        if (self.profile_id is None) != (self.profile_owner is None):
            raise ValueError(
                "An IM endpoint states both profile identity and actual owner"
            )
        return self


class EmailEndpointDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EndpointKind.EMAIL]
    mailbox_address: str = Field(min_length=3)


class ImportedEndpointDescriptor(BaseModel):
    """One non-routable speaker from an externally supplied transcript."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EndpointKind.IMPORTED]
    source: str = Field(min_length=1)
    conversation: str = Field(min_length=1)
    role: ImportedSpeakerRole
    name: str = Field(min_length=1)


EndpointDescriptor = Annotated[
    ContextEndpointDescriptor
    | ImEndpointDescriptor
    | EmailEndpointDescriptor
    | ImportedEndpointDescriptor,
    Field(discriminator="kind"),
]


def resolve_endpoint_authority(descriptor: EndpointDescriptor) -> MessageAuthority:
    """The one descriptor-to-authority rule, total over the closed union above.

    A Task endpoint is an agent's, this Task's or another's (whether it is the viewer's own is
    the sender endpoint's fact, not authority's); an IM endpoint (including the
    Dashboard, whose endpoint is registered as an IM session) is the
    operator; an email endpoint is externally sourced; an imported speaker
    carries the authority its recorded `ImportedSpeakerRole` states. No
    member is a default -- every branch is a fact about the descriptor, and a
    descriptor kind this match does not name is a defect surfaced immediately
    rather than a value that is guessed
    (MESSAGE-AUTHORITY-002).
    """

    if isinstance(descriptor, ContextEndpointDescriptor):
        return MessageAuthority.AGENT
    if isinstance(descriptor, ImEndpointDescriptor):
        return MessageAuthority.USER
    if isinstance(descriptor, EmailEndpointDescriptor):
        return MessageAuthority.EXTERNAL
    if isinstance(descriptor, ImportedEndpointDescriptor):
        if descriptor.role is ImportedSpeakerRole.USER:
            return MessageAuthority.USER
        return MessageAuthority.AGENT
    raise TypeError(
        "resolve_endpoint_authority: unmatched EndpointDescriptor variant; "
        f"actual_type={type(descriptor).__module__}.{type(descriptor).__qualname__}"
    )


class CommunicationEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: EndpointId
    descriptor: EndpointDescriptor

    @model_validator(mode="after")
    def _validate_descriptor_matches_identity(self) -> Self:
        EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT,
            endpoint_id=self.endpoint_id,
        )
        parsed = parse_endpoint_id(self.endpoint_id)
        if parsed is None or parsed.kind is not self.descriptor.kind:
            raise ValueError(
                "CommunicationEndpoint.descriptor: kind must match EndpointId; "
                f"endpoint_id={self.endpoint_id!r} descriptor={self.descriptor!r}"
            )
        if isinstance(self.descriptor, ContextEndpointDescriptor):
            if parsed.context_id != self.descriptor.context_id:
                raise ValueError(
                    "Context endpoint descriptor has another owner identity"
                )
        if isinstance(self.descriptor, ImEndpointDescriptor):
            expected_session = self.descriptor.session or ""
            setup_recipient = self.descriptor.session is None and bool(
                self.descriptor.setup_person
            )
            if setup_recipient:
                route_matches = self.endpoint_id == im_setup_person_endpoint_id(
                    self.descriptor.platform,
                    self.descriptor.connection,
                    self.descriptor.setup_person,
                )
            else:
                route_matches = (
                    parsed.platform == self.descriptor.platform
                    and parsed.connection == self.descriptor.connection
                    and parsed.session == expected_session
                )
            if not route_matches:
                raise ValueError(
                    "CommunicationEndpoint.descriptor: IM route mismatch; "
                    f"endpoint_id={self.endpoint_id!r} descriptor={self.descriptor!r}"
                )
        if isinstance(self.descriptor, EmailEndpointDescriptor):
            canonical_mailbox = canonical_email_mailbox(self.descriptor.mailbox_address)
            if (
                self.descriptor.mailbox_address != canonical_mailbox
                or parsed.mailbox_address != canonical_mailbox
            ):
                raise ValueError(
                    "CommunicationEndpoint.descriptor: Email route mismatch; "
                    f"endpoint_id={self.endpoint_id!r} descriptor={self.descriptor!r}"
                )
        if isinstance(self.descriptor, ImportedEndpointDescriptor):
            if (
                parsed.source != self.descriptor.source
                or parsed.conversation != self.descriptor.conversation
                or parsed.speaker_role != self.descriptor.role.value
            ):
                raise ValueError(
                    "CommunicationEndpoint.descriptor: imported identity mismatch; "
                    f"endpoint_id={self.endpoint_id!r} descriptor={self.descriptor!r}"
                )
        return self


class ChannelDefinition(BaseModel):
    """A Channel is an identity, a name, and — through membership — who is in it.

    It carries no kind. Task ownership, operator visibility, and IM session
    identity are all read from the member Endpoints, which already hold them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    name: ChannelName = Field(min_length=1)

    @field_validator("channel_id")
    @classmethod
    def _validate_channel_id(cls, value: ChannelId) -> ChannelId:
        if not str(value).strip():
            raise ValueError(
                "ChannelDefinition.channel_id: expected non-empty identity; "
                f"channel_id={value!r}"
            )
        return value


@unique
class MessageAddressing(StrEnum):
    """Whether one posted Message addresses the Channel's Task members.

    ``DIRECTED`` enters a member Task's inbox and wakes it. ``AMBIENT`` is
    Channel history only: the conversation is recorded and readable by anyone
    who can read the Channel, and it interrupts nobody. Every producer but
    provider ingress is ``DIRECTED``, which is also what a payload written
    before this field existed reads as.
    """

    DIRECTED = "directed"
    AMBIENT = "ambient"


class MessageFigures(BaseModel):
    """What a count of deliveries and answers needs of one, beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    occurred_at: OccurredAt
    # A response to a card; otherwise a text or media.
    answers: bool = False


class UnreachedAuthor(BaseModel):
    """The author of a Message whom a reply posted beside it does not reach."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    # How to answer them instead; None where nothing reaches them.
    way: str | None


class PostedCommunicationMessage(BaseModel):
    """One Message: what its row stores, what posts it and what every reader reads."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    content: MessageContent
    attachments: tuple[ResourceAttachment, ...]
    reply_to: MessageId | None
    occurred_at: OccurredAt
    origin: CommunicationSource | None
    addressing: MessageAddressing = MessageAddressing.DIRECTED
    # News the Dashboard reader is notified of until their read cursor passes it.
    alert: bool = False
    # The CodeRun that posted it; absent for every other author.
    code_run_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What a parent's narrower work lets the child do for it.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What took the Message in from outside stated it; `arrived_post` asks for it.
    unreached_author: UnreachedAuthor | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_response_identity(self) -> Self:
        if isinstance(self.content, InteractionResponseContent):
            if self.reply_to is None:
                raise ValueError(
                    "PostedCommunicationMessage.reply_to: interaction response "
                    f"requires its request MessageId; message_id={self.message_id!r}"
                )
        return self


__all__ = [
    "ChannelDefinition",
    "ChannelName",
    "CommunicationEndpoint",
    "ContextEndpointDescriptor",
    "EmailEndpointDescriptor",
    "EndpointDescriptor",
    "ImEndpointDescriptor",
    "ImportedEndpointDescriptor",
    "InteractionRequestContent",
    "InteractionResponseContent",
    "MediaMessageContent",
    "MessageAddressing",
    "MessageContent",
    "MessageContentKind",
    "PostedCommunicationMessage",
    "TextMessageContent",
    "UnreachedAuthor",
    "resolve_endpoint_authority",
]
