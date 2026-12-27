"""Typed channel contracts shared by Plugins and Public HTTP."""

from enum import StrEnum, unique
from typing import Annotated, Literal, Self

from perdura.abi.execution.run_inbox_delivery import (
    InputClaim,
    RunInboxDeliveryPhase,
)
from perdura.abi.plugin.interaction_protocol import (
    InteractionIntent,
    InteractionRequest,
    InteractionResponse,
)
from perdura.abi.plugin.permission import PermissionDisclosure
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OperationId,
    ResourceId,
    RunId,
    StepId,
    SubscriptionId,
)
from perdura.primitive.secret_input import SecretInput
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)


class CommunicationOriginKind(StrEnum):
    STEP = "step"
    OPERATION = "operation"


class CommunicationOrigin(BaseModel):
    """Exact execution provenance; identities are never inferred from one another."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[CommunicationOriginKind.STEP] = CommunicationOriginKind.STEP
    context_id: ContextId
    run_id: RunId
    step_id: StepId


class OperationCommunicationOrigin(BaseModel):
    """A live held operation retains its real originating execution and goal."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[CommunicationOriginKind.OPERATION] = CommunicationOriginKind.OPERATION
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    operation_id: OperationId
    goal_epoch: int = Field(ge=0)


CommunicationSource = Annotated[
    CommunicationOrigin | OperationCommunicationOrigin, Field(discriminator="kind")
]


CHANNEL_SEND_SECRET_INPUTS = (SecretInput(path="text", sink="im.send.text"),)
"""The text of a sent message may carry a secret reference. The Message is
committed with it; the delivery fills it, under this declaration, when it sends."""


@unique
class ChannelOperation(StrEnum):
    """Operation authority for the shared Plugin-owned channel surface."""

    SEND = "communication.channel.send"
    MESSAGES = "communication.channel.messages"
    THREAD = "communication.channel.thread"
    ATTACH_IM_SESSION = "communication.channel.attach_im_session"
    DETACH_IM_SESSION = "communication.channel.detach_im_session"


class ChannelSendIntent(BaseModel):
    """Closed user input retained as typed data throughout message execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    text: str | OpaqueSecretRef
    files: tuple[str, ...] = ()
    reply_to_message_id: str = ""
    alert: StrictBool = False

    @field_validator("text")
    @classmethod
    def _nonempty_text(cls, value: str | OpaqueSecretRef) -> str | OpaqueSecretRef:
        if isinstance(value, str) and not value.strip():
            raise ValueError("Channel send requires nonempty text")
        return value

    @field_validator("files")
    @classmethod
    def _nonempty_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not path.strip() for path in value):
            raise ValueError("Channel files require nonempty paths")
        return value


class ChannelHistoryIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    limit: Annotated[StrictInt, Field(ge=1)] = 50
    cursor: str | None = None
    reply_to_message_id: MessageId | None = None


class IMSessionBindingIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)
    chat_id: str = Field(min_length=1)
    title: str = ""
    display_name: str = ""


class ChannelSenderIdentity(BaseModel, frozen=True):
    endpoint_id: str
    endpoint_kind: str
    display_name: str
    transport_label: str | None = None
    avatar_label: str
    is_user: bool = False
    is_operator: bool = False
    # The Task this endpoint belongs to: the Task itself for a Task endpoint, the
    # owning Task for an IM session, and absent for the kernel. Same derivation as
    # ChannelParticipant.task_id, which states it for a Channel member rather than
    # for the sender of one Message.
    context_id: ContextId | None = None


class ChannelAttachmentView(BaseModel, frozen=True):
    """One attachment stated to a consumer that can resolve a ResourceId.

    The Dashboard exchanges the id for a download over an HTTP endpoint, so the
    id is spendable here. The Agent surface uses ``ProjectedAttachment``.
    """

    resource_id: ResourceId
    name: str
    media_type: str


class ProjectedAttachment(BaseModel):
    """One attachment surfaced to the Agent by its absolute capability path.

    Ephemeral: an Agent reads this shape from tool projections such as
    ``channel.messages()``, and the Step prompt renders the same path by
    joining the Task-private root onto a mailbox item's stored
    ``DurableProjectedAttachment.path`` suffix, under the same ``path`` field
    name. It is never itself persisted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    path: str


class ChannelMessageReplySummaryView(BaseModel, frozen=True):
    reply_count: int = Field(ge=1)


class ChannelLastMessageView(BaseModel, frozen=True):
    """What a Channel said most recently, stated where Channels are listed.

    Shares the shape of the reply-parent view and none of its meaning: that one
    answers "what does this Message answer", this one answers "what happened in
    here last". The part they genuinely share — how a Message is reduced to one
    bounded line — is shared as code, not as a name.
    """

    message_id: MessageId
    sender_display_name: str
    preview: str = Field(min_length=1, max_length=512)


class ChannelMessageReplyParentView(BaseModel, frozen=True):
    """What a Message answers, stated where the answer is read.

    A consumer cannot be asked to find the parent among the pages it happens to
    hold: an older reply's parent is routinely outside all of them.
    """

    message_id: MessageId
    sender_identity: ChannelSenderIdentity
    preview: str = Field(min_length=1, max_length=512)


class ChannelMessageOriginView(BaseModel, frozen=True):
    """The execution that posted a Message."""

    context_id: ContextId
    # The Inference that submitted the CodeRun; absent for subscription code.
    inference_id: InferenceAddress | None
    code_run_id: str

    @property
    def kind(self) -> CommunicationOriginKind:
        """The kind a package of v0.1.4 tells origins apart by."""

        return CommunicationOriginKind.STEP

    @property
    def run_id(self) -> RunId:
        """The Run a package of v0.1.4 reads: the Inference, or the code itself."""

        return RunId(str(self.inference_id or self.code_run_id))

    @property
    def step_id(self) -> StepId:
        """The Step a package of v0.1.4 reads: the CodeRun."""

        return StepId(self.code_run_id)


class ChannelMessageMeta(BaseModel, frozen=True):
    name: str
    sender_endpoint_id: str
    sender_name: str
    sender_is_user: bool
    sender_identity: ChannelSenderIdentity
    origin: ChannelMessageOriginView | None
    reply_parent: ChannelMessageReplyParentView | None = None
    reply_summary: ChannelMessageReplySummaryView | None = None

    @field_validator("origin", mode="before")
    @classmethod
    def _read_step_origin(cls, value: object) -> object:
        if not isinstance(value, CommunicationOrigin | OperationCommunicationOrigin):
            return value
        return ChannelMessageOriginView(
            context_id=value.context_id,
            inference_id=InferenceAddress(str(value.run_id)),
            code_run_id=str(value.step_id),
        )


class AddressableCommunicationOrigin(BaseModel, frozen=True, extra="forbid"):
    context_id: ContextId


class AddressableChannelMessageMeta(BaseModel, frozen=True, extra="forbid"):
    name: str
    sender_endpoint_id: str
    sender_name: str
    sender_is_user: bool
    sender_identity: ChannelSenderIdentity
    origin: AddressableCommunicationOrigin | None
    reply_parent: ChannelMessageReplyParentView | None = None
    reply_summary: ChannelMessageReplySummaryView | None = None


class ChannelRunInboxDeliveryView(BaseModel, frozen=True):
    """A delivery as a package of v0.1.4 reads it: an Inference is its Run and Step."""

    context_id: ContextId
    run_id: RunId
    phase: RunInboxDeliveryPhase
    step_id: StepId | None
    # The receiving Run failed and nothing will replace it by itself, so the
    # Message it took in stays answered by that failure.
    run_failed: bool

    @model_validator(mode="after")
    def _validate_phase_step(self) -> Self:
        if self.phase is RunInboxDeliveryPhase.PENDING:
            if self.step_id is not None:
                raise ValueError(
                    "ChannelRunInboxDeliveryView: pending delivery forbids step_id; "
                    f"run_id={self.run_id!r} step_id={self.step_id!r}"
                )
            return self
        if self.step_id is None:
            raise ValueError(
                "ChannelRunInboxDeliveryView: reserved or consumed delivery requires "
                f"step_id; run_id={self.run_id!r} phase={self.phase.value!r}"
            )
        return self


class ChannelInferenceInboxDeliveryPhase(StrEnum):
    PENDING = RunInboxDeliveryPhase.PENDING.value
    RESERVED = RunInboxDeliveryPhase.RESERVED.value
    CONSUMED = RunInboxDeliveryPhase.CONSUMED.value


class ChannelInferenceInboxDeliveryView(BaseModel, frozen=True):
    """One Inference's delivery of a Message, and what took the Message in.

    A consumed delivery names exactly one receiver: the Inference that read
    the Message, or the claim of awaiting code, a subscription or the router.
    """

    context_id: ContextId
    inference_id: InferenceAddress
    phase: ChannelInferenceInboxDeliveryPhase
    # The Inference that read the Message, which may be a later one than the
    # Inference it was delivered to.
    read_by_inference_id: InferenceAddress | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    claimed_by: InputClaim | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The receiving Inference failed and nothing will replace it by itself, so the
    # Message it took in stays answered by that failure.
    inference_failed: bool

    @model_validator(mode="after")
    def _validate_receiver(self) -> Self:
        receivers = (self.read_by_inference_id, self.claimed_by).count(None)
        consumed = self.phase is ChannelInferenceInboxDeliveryPhase.CONSUMED
        if receivers != (1 if consumed else 2):
            raise ValueError("Only a consumed delivery names its one receiver")
        return self

    def as_run_delivery(self) -> ChannelRunInboxDeliveryView:
        """This delivery as a package of v0.1.4 reads it."""

        phase = RunInboxDeliveryPhase(self.phase.value)
        return ChannelRunInboxDeliveryView(
            context_id=self.context_id,
            run_id=RunId(str(self.inference_id)),
            phase=phase,
            step_id=None
            if phase is RunInboxDeliveryPhase.PENDING
            else StepId(str(self.read_by_inference_id or self.inference_id)),
            run_failed=self.inference_failed,
        )


class _PackageBuiltDelivery(ChannelInferenceInboxDeliveryView):
    """A delivery a package of v0.1.4 built, which reads back as it was built."""

    built: ChannelRunInboxDeliveryView = Field(exclude=True)

    @classmethod
    def of(cls, delivery: ChannelRunInboxDeliveryView) -> Self:
        consumed = delivery.phase is RunInboxDeliveryPhase.CONSUMED
        return cls(
            context_id=delivery.context_id,
            inference_id=InferenceAddress(str(delivery.run_id)),
            phase=ChannelInferenceInboxDeliveryPhase(delivery.phase.value),
            read_by_inference_id=InferenceAddress(str(delivery.step_id))
            if consumed
            else None,
            inference_failed=delivery.run_failed,
            built=delivery,
        )

    def as_run_delivery(self) -> ChannelRunInboxDeliveryView:
        return self.built


class ChannelMessageDataKind(StrEnum):
    TEXT = "text"
    MEDIA = "media"
    INTERACTION_REQUEST = "interaction_request"
    INTERACTION_RESPONSE = "interaction_response"


class ChannelTextMessageData(BaseModel, frozen=True):
    kind: Literal[ChannelMessageDataKind.TEXT] = ChannelMessageDataKind.TEXT
    text: str


class ChannelMediaMessageData(BaseModel, frozen=True):
    kind: Literal[ChannelMessageDataKind.MEDIA] = ChannelMessageDataKind.MEDIA
    caption: str
    media_type: str


class InteractionRequestLifecycleState(StrEnum):
    DELIVERY_PENDING = "delivery_pending"
    AWAITING_RESPONSE = "awaiting_response"
    ANSWERED = "answered"
    DELIVERY_FAILED = "delivery_failed"
    INVALID = "invalid"
    # The owning Task ended before anyone replied, so no reply can be accepted.
    # Distinct from INVALID, which reports a duplicated delivery record.
    UNANSWERABLE = "unanswerable"
    # The Host refused under its own policy. The card explains that refusal
    # and names later remediation. It is not an operator decision.
    POLICY_REFUSED = "policy_refused"


class InteractionDeliveryErrorView(BaseModel, frozen=True):
    category: str
    detail: str
    # The provider never confirmed the send, so it may have arrived.
    possibly_delivered: bool = Field(default=False, exclude_if=lambda value: not value)


class InteractionAskerState(StrEnum):
    """What became of the code whose call asked, when it no longer waits."""

    CODE_ENDED = "code_ended"
    TAKEN_BACK = "taken_back"


class InteractionRequestLifecycleView(BaseModel, frozen=True):
    state: InteractionRequestLifecycleState
    delivery_id: str = ""
    provider_message_id: str = ""
    error: InteractionDeliveryErrorView | None = None
    # Absent while the code waits. With an open card, `code_ended` says that an
    # approval still carries the call out; with an unanswerable one, why it closed.
    asker: InteractionAskerState | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ModelPermissionRequestView(BaseModel, frozen=True, extra="forbid"):
    """Agent-facing identity of an approval over Host-private model settings."""

    intent: Literal[InteractionIntent.APPROVAL] = InteractionIntent.APPROVAL
    disclosure: Literal[PermissionDisclosure.MODEL_CONFIGURATION] = (
        PermissionDisclosure.MODEL_CONFIGURATION
    )
    model_id: str = Field(min_length=1)


AgentInteractionRequest = InteractionRequest | ModelPermissionRequestView


class ChannelInteractionRequestData(BaseModel, frozen=True):
    kind: Literal[ChannelMessageDataKind.INTERACTION_REQUEST] = (
        ChannelMessageDataKind.INTERACTION_REQUEST
    )
    context_id: ContextId
    # None for a card a subscription raised, which no Inference owns.
    inference_id: InferenceAddress | None = Field(
        validation_alias=AliasChoices("inference_id", "run_id")
    )
    subscription_id: SubscriptionId | None = None
    request: InteractionRequest
    lifecycle: InteractionRequestLifecycleView

    @property
    def run_id(self) -> RunId | None:
        """The Run a package of v0.1.4 reads: the Inference that asked."""

        return None if self.inference_id is None else RunId(str(self.inference_id))


class ChannelInteractionResponseData(BaseModel, frozen=True):
    kind: Literal[ChannelMessageDataKind.INTERACTION_RESPONSE] = (
        ChannelMessageDataKind.INTERACTION_RESPONSE
    )
    response: InteractionResponse


class ChannelInteractionDecisionData(BaseModel, frozen=True):
    """A response as the Dashboard reads it: the answer and what the decision did."""

    kind: Literal[ChannelMessageDataKind.INTERACTION_RESPONSE] = (
        ChannelMessageDataKind.INTERACTION_RESPONSE
    )
    response: InteractionResponse
    # The Host answered from the person's saved rules or access level.
    answered_by_policy: bool = False


ChannelMessageData = Annotated[
    ChannelTextMessageData
    | ChannelMediaMessageData
    | ChannelInteractionRequestData
    | ChannelInteractionDecisionData,
    Field(discriminator="kind"),
]


class AddressableChannelInteractionRequestData(BaseModel, frozen=True, extra="forbid"):
    kind: Literal[ChannelMessageDataKind.INTERACTION_REQUEST] = (
        ChannelMessageDataKind.INTERACTION_REQUEST
    )
    context_id: ContextId
    request: InteractionRequest
    lifecycle: InteractionRequestLifecycleView


AddressableChannelMessageData = Annotated[
    ChannelTextMessageData
    | ChannelMediaMessageData
    | AddressableChannelInteractionRequestData
    | ChannelInteractionResponseData,
    Field(discriminator="kind"),
]


def _require_unique_inference_inbox_deliveries(
    deliveries: list[ChannelInferenceInboxDeliveryView],
    *,
    location: str,
    message_id: MessageId,
) -> None:
    inference_ids = tuple(
        (delivery.context_id, delivery.inference_id) for delivery in deliveries
    )
    if len(inference_ids) != len(frozenset(inference_ids)):
        raise ValueError(
            f"{location}.inference_inbox_deliveries: expected unique Inference addresses; "
            f"message_id={message_id!r} inference_ids={inference_ids!r}"
        )


class UnreadableRecord(BaseModel, frozen=True):
    """The kind and the key of a stored row that does not read."""

    kind: str
    key: str


class ChannelMessageView(BaseModel, frozen=True):
    """One projected Message for a consumer that can resolve a ResourceId."""

    message_id: MessageId
    observation_position: LogPosition = Field(default=LogPosition(0), ge=0)
    channel: ChannelId
    meta: ChannelMessageMeta
    data: ChannelMessageData
    attachments: list[ChannelAttachmentView] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    inference_inbox_deliveries: list[ChannelInferenceInboxDeliveryView] = Field(
        validation_alias=AliasChoices(
            "inference_inbox_deliveries", "run_inbox_deliveries"
        )
    )
    # The damaged stored row for which nobody answers this Message.
    unreadable: UnreadableRecord | None = None
    created_at: float

    @property
    def run_inbox_deliveries(self) -> list[ChannelRunInboxDeliveryView]:
        """The deliveries as a package of v0.1.4 reads them."""

        return [item.as_run_delivery() for item in self.inference_inbox_deliveries]

    @field_validator("inference_inbox_deliveries", mode="before")
    @classmethod
    def _read_run_deliveries(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        return [
            _PackageBuiltDelivery.of(item)
            if isinstance(item, ChannelRunInboxDeliveryView)
            else item
            for item in value
        ]

    @model_validator(mode="after")
    def _validate_unique_inference_inbox_deliveries(self) -> Self:
        _require_unique_inference_inbox_deliveries(
            self.inference_inbox_deliveries,
            location="ChannelMessageView",
            message_id=self.message_id,
        )
        return self


class AgentChannelInteractionRequestData(BaseModel, frozen=True, extra="forbid"):
    kind: Literal[ChannelMessageDataKind.INTERACTION_REQUEST] = (
        ChannelMessageDataKind.INTERACTION_REQUEST
    )
    context_id: ContextId
    request: AgentInteractionRequest
    lifecycle: InteractionRequestLifecycleView


AgentChannelMessageData = Annotated[
    ChannelTextMessageData
    | ChannelMediaMessageData
    | AgentChannelInteractionRequestData
    | ChannelInteractionResponseData,
    Field(discriminator="kind"),
]


class AgentChannelMessageView(BaseModel, frozen=True):
    """One projected Message for the Agent, whose files use capability paths.

    Attachments use absolute capability paths and provenance addresses Contexts.
    """

    message_id: MessageId
    channel: ChannelId
    meta: AddressableChannelMessageMeta
    data: AgentChannelMessageData
    attachments: list[ProjectedAttachment] = Field(
        default_factory=list,
        json_schema_extra={"default": []},
    )
    created_at: float


class AgentChannelMessagePage(BaseModel, frozen=True, extra="forbid"):
    """One newest-first Agent page bounded by a canonical Message identity.

    ``messages`` is required, the way ``AgentChannelReplyThreadPage`` requires
    ``root`` and ``replies``: a reply that omits it fails validation instead
    of validating as an empty page (RETURN-SHAPE-002).
    """

    messages: list[AgentChannelMessageView]
    has_more: bool
    next_cursor: MessageId | None = None


class SentMessageDeliveryState(StrEnum):
    """What the provider deliveries of one posted Message have reached."""

    # No provider delivery exists for the Message: nothing external receives it.
    NOT_ROUTED = "not_routed"
    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"


class SentMessageDelivery(BaseModel, frozen=True, extra="forbid"):
    """The provider delivery of one Message a Task posted, read from Job state.

    ``DELIVERED`` means every provider delivery of the Message was acknowledged
    by its provider; ``FAILED`` means one was abandoned, and the error is the
    one that delivery recorded. ``possibly_delivered`` repeats that error's own
    statement that the request may have reached the provider.
    """

    message_id: MessageId
    state: SentMessageDeliveryState
    error_category: str = ""
    error_detail: str = ""
    possibly_delivered: bool = False


class IMSessionBindingStatus(StrEnum):
    """Whether one IM session is bound to the reading Context."""

    DISCOVERED = "discovered"
    ATTACHED = "attached"


class IMSessionBinding(BaseModel, frozen=True, extra="forbid"):
    """An explicit attachment to one Context, or an unbound discovered session."""

    status: IMSessionBindingStatus
    channel_id: ChannelId | None = None
    owner_context_id: ContextId | None = None

    @model_validator(mode="after")
    def _require_attachment_identity(self) -> Self:
        attached = self.status is IMSessionBindingStatus.ATTACHED
        if attached != (
            self.channel_id is not None and self.owner_context_id is not None
        ):
            raise ValueError(
                "Attached IM session requires its exact Channel and Context"
            )
        if not attached and (
            self.channel_id is not None or self.owner_context_id is not None
        ):
            raise ValueError("Discovered IM session has no attachment identity")
        return self


class ChannelReplyThreadPage(BaseModel, frozen=True):
    root: ChannelMessageView
    replies: list[ChannelMessageView]
    has_more: bool
    next_cursor: MessageId | None


class AgentChannelReplyThreadPage(BaseModel, frozen=True):
    root: AgentChannelMessageView
    replies: list[AgentChannelMessageView]
    has_more: bool
    next_cursor: MessageId | None


__all__ = (
    "CHANNEL_SEND_SECRET_INPUTS",
    "AddressableChannelInteractionRequestData",
    "AddressableChannelMessageData",
    "AddressableChannelMessageMeta",
    "AddressableCommunicationOrigin",
    "AgentChannelInteractionRequestData",
    "AgentChannelMessageData",
    "AgentChannelMessagePage",
    "AgentChannelMessageView",
    "AgentChannelReplyThreadPage",
    "AgentInteractionRequest",
    "ChannelAttachmentView",
    "ChannelInferenceInboxDeliveryPhase",
    "ChannelInferenceInboxDeliveryView",
    "ChannelInteractionDecisionData",
    "ChannelInteractionRequestData",
    "ChannelInteractionResponseData",
    "ChannelLastMessageView",
    "ChannelMediaMessageData",
    "ChannelMessageData",
    "ChannelMessageDataKind",
    "ChannelMessageMeta",
    "ChannelMessageOriginView",
    "ChannelMessageReplyParentView",
    "ChannelMessageReplySummaryView",
    "ChannelMessageView",
    "ChannelOperation",
    "ChannelReplyThreadPage",
    "ChannelRunInboxDeliveryView",
    "ChannelSenderIdentity",
    "ChannelTextMessageData",
    "CommunicationOrigin",
    "CommunicationOriginKind",
    "CommunicationSource",
    "IMSessionBinding",
    "IMSessionBindingStatus",
    "InteractionAskerState",
    "InteractionDeliveryErrorView",
    "InteractionRequestLifecycleState",
    "InteractionRequestLifecycleView",
    "ModelPermissionRequestView",
    "OperationCommunicationOrigin",
    "ProjectedAttachment",
    "SentMessageDelivery",
    "SentMessageDeliveryState",
)
