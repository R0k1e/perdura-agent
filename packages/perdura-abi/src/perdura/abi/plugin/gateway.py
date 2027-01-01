"""Gateway transport contracts owned by the plugin mechanism layer."""

from __future__ import annotations

import enum
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, NewType, Protocol, runtime_checkable

from perdura.abi.json import JsonObject
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.interaction import Interaction
from perdura.abi.plugin.localized_text import LocalizedText
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.security import (
    SecretResolverPort,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    OperationId,
    ResourceId,
)
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from returns.result import Result

if TYPE_CHECKING:
    from perdura.abi.plugin.im_profile import IMPluginProfileConfig


GatewayProfileId = NewType("GatewayProfileId", str)
GatewaySessionId = NewType("GatewaySessionId", str)
IM_SESSION_HANDLE_TYPE = "IMSessionHandle"
"""Type-boundary rationale: provider SDK payloads are intentionally opaque at the gateway ABI.

The concrete IM provider owns the runtime type and lifecycle of these raw
payloads. The ABI must carry them without importing a provider SDK or inventing
a lossy closed model; all gateway-owned configuration and metadata maps use the
immutable ``JsonObject`` contract instead.
"""
IM_UNTITLED_CONVERSATION_LABEL = "Untitled conversation"


class QueueBackpressurePolicy(enum.StrEnum):
    """Behavior when a bounded external-ingress queue reaches its limit."""

    BLOCK = "block"
    SHED_WITH_ERROR = "shed_with_error"


class IngressQueueConfigPort(Protocol):
    @property
    def maxsize(self) -> int: ...

    @property
    def backpressure_policy(self) -> QueueBackpressurePolicy: ...


class IngressQueuesConfigPort(Protocol):
    @property
    def feishu(self) -> IngressQueueConfigPort: ...

    @property
    def email(self) -> IngressQueueConfigPort: ...

    @property
    def weixin(self) -> IngressQueueConfigPort: ...


class IngressQueueConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    maxsize: int = Field(ge=1)
    backpressure_policy: QueueBackpressurePolicy


class IngressQueuesConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    feishu: IngressQueueConfig = Field(
        default_factory=lambda: IngressQueueConfig(
            maxsize=512,
            backpressure_policy=QueueBackpressurePolicy.BLOCK,
        )
    )
    email: IngressQueueConfig = Field(
        default_factory=lambda: IngressQueueConfig(
            maxsize=256,
            backpressure_policy=QueueBackpressurePolicy.BLOCK,
        )
    )
    weixin: IngressQueueConfig = Field(
        default_factory=lambda: IngressQueueConfig(
            maxsize=512,
            backpressure_policy=QueueBackpressurePolicy.BLOCK,
        )
    )


class IMSetupSessionState(enum.StrEnum):
    STARTING = "starting"
    WAITING_FOR_SCAN = "waiting_for_scan"
    WAITING_FOR_USER_INPUT = "waiting_for_user_input"
    WAITING_FOR_EXTERNAL_VERIFICATION = "waiting_for_external_verification"
    READY = "ready"
    COMPLETED = "completed"
    EXPIRED = "expired"
    FAILED = "failed"
    CANCELLED = "cancelled"


class UnsupportedIMOwnerScopeError(ValueError):
    """Provider refusal before scoped setup acquires or persists resources."""

    def __init__(self, *, platform: str, owner_scope: OwnerScopeKind) -> None:
        self.platform = platform
        self.owner_scope = owner_scope
        super().__init__(
            "IM provider does not support the requested owner scope; "
            f"platform={platform!r} owner_scope={owner_scope.value!r}"
        )


TERMINAL_IM_SETUP_SESSION_STATES: frozenset[IMSetupSessionState] = frozenset(
    {
        IMSetupSessionState.COMPLETED,
        IMSetupSessionState.EXPIRED,
        IMSetupSessionState.FAILED,
        IMSetupSessionState.CANCELLED,
    }
)


class IMSetupSessionStartRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str
    name: str = "main"
    owner: IMProfileOwner
    fields: JsonObject = Field(default_factory=dict, exclude=True)
    force_new_login: bool = False


class IMBrowserSignInChallenge(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    verification_uri: str
    user_code: str
    is_follow_up: bool = False


class IMSetupSessionStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    platform: str
    name: str
    state: IMSetupSessionState
    qr_content: str | None = None
    qr_artifact: str | None = None
    browser_challenge: IMBrowserSignInChallenge | None = None
    expire_at: int | None = None
    guide: str = ""
    recovery_code: str = ""
    message: str = ""
    missing_fields: tuple[str, ...] = ()
    secret_refs: dict[str, str] = Field(default_factory=dict)


class GatewaySetupSessionPort(Protocol):
    async def start_gateway_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus: ...

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus: ...

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus: ...

    async def refresh_gateway_session(
        self,
        session_id: str,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus: ...

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus: ...

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus: ...

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus: ...

    def get_setup_session_owner(self, session_id: str) -> IMProfileOwner: ...

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus: ...

    async def cancel_gateway_session_and_wait(
        self, session_id: str
    ) -> IMSetupSessionStatus: ...

    def watch_gateway_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]: ...


def gateway_profile_id(
    owner: IMProfileOwner, platform: str, connection_name: str
) -> GatewayProfileId:
    """Construct one opaque profile identity bound to its explicit real owner."""
    return GatewayProfileId(
        sha256(
            "\x00".join(
                (owner.scope.value, owner.owner_id, platform, connection_name)
            ).encode()
        ).hexdigest()
    )


class GatewayProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: GatewayProfileId
    owner: IMProfileOwner
    platform: str = Field(min_length=1)
    connection_name: str = Field(min_length=1)
    retired: bool = False
    agent_identity: str = ""
    """Which account the Agent itself is on this connection's provider.

    A Telegram bot's username, a Feishu bot's open_id. It is resolved once,
    where the connection is verified, and committed here so that deciding "this
    group message names me" needs no live lookup — the committed webhook
    ingress path must reach the same answer from replayed data alone. Empty
    means it was never resolved, and every consumer reads that as "cannot
    tell" rather than as "not me".
    """


class IMProfileStatus(enum.StrEnum):
    """Whether one configured IM profile is usable yet.

    This is a profile's usability, not a connection's establishment lifecycle:
    the states a caller must distinguish before deciding whether to finish
    configuration, reconnect, or start using the profile.
    """

    FAILED = "failed"
    INCOMPLETE = "incomplete"
    CONFIGURED = "configured"
    READY = "ready"


def im_profile_status(
    *,
    failed: bool,
    runtime_ready: bool,
    configured: bool,
) -> IMProfileStatus:
    """Derive one profile's status from the three facts that decide it.

    Ordering is a precedence, not a lifecycle: a reported runtime failure is
    what the caller must act on even when an earlier generation reached ready,
    and a ready runtime proves configuration completeness on its own.
    """
    if failed:
        return IMProfileStatus.FAILED
    if runtime_ready:
        return IMProfileStatus.READY
    if configured:
        return IMProfileStatus.CONFIGURED
    return IMProfileStatus.INCOMPLETE


class GatewaySession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: GatewaySessionId
    profile_id: GatewayProfileId
    platform: str = Field(min_length=1)
    connection_name: str = Field(min_length=1)
    title: str = ""
    display_name: str = ""


class IMDiscoveredSession(BaseModel):
    """Strict agent-facing projection of one canonical IM session."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    channel_id: ChannelId | None = None
    owner_context_id: ContextId | None = None
    status: str = "discovered"
    title: str = ""
    display_name: str = ""


class IMActivationStatus(enum.StrEnum):
    """Where one activation call found the profile.

    ``CONNECTED`` is stated only on the provider's acknowledgement of the
    verification greeting, on a first call and on every later one. A greeting
    that is posted and not yet settled is ``ATTACHED_VERIFICATION_PENDING``,
    which is neither a success nor a failure.
    """

    CONNECTED = "connected"
    ATTACHED_VERIFICATION_PENDING = "attached_verification_pending"
    ATTACHED_VERIFICATION_FAILED = "attached_verification_failed"
    # The person's own first message attached the session and is in the
    # Context's conversation; no greeting was posted for it.
    ATTACHED_BY_FIRST_MESSAGE = "attached_by_first_message"


class IMActivationResult(BaseModel):
    """One final result for configured-profile activation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: IMActivationStatus
    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)
    activation_phase: IMActivationPhase
    next_action: IMActivationNextAction
    context_addressable: bool
    attached_session_id: str = ""
    channel_id: str = ""
    # The attached session is the direct conversation of the person who
    # completed this connection's setup: theirs by its id, or opened by the
    # bot's greeting to them. Sending there needs no approval.
    setup_person_conversation: bool = False
    verification_supported: bool = True
    verification_delivered: bool = False
    verification_message_id: str = ""
    verification_error_type: str = ""
    verification_error: str = ""
    verification_possibly_delivered: bool = False

    @model_validator(mode="after")
    def validate_state_contract(self) -> IMActivationResult:
        if not self.attached_session_id or not self.channel_id:
            raise ValueError(
                "IMActivationResult attached state requires non-empty "
                "attached_session_id and channel_id"
            )
        if self.status is IMActivationStatus.CONNECTED:
            if not self.context_addressable:
                raise ValueError(
                    "IMActivationResult connected state requires task addressability"
                )
            if self.verification_supported and (
                not self.verification_delivered or not self.verification_message_id
            ):
                raise ValueError(
                    "IMActivationResult connected state requires delivered "
                    "verification evidence"
                )
            return self
        if self.status is IMActivationStatus.ATTACHED_BY_FIRST_MESSAGE:
            if (
                not self.context_addressable
                or self.verification_delivered
                or self.verification_message_id
            ):
                raise ValueError(
                    "IMActivationResult first-message attachment requires task "
                    "addressability without a posted greeting"
                )
            return self
        if self.status is IMActivationStatus.ATTACHED_VERIFICATION_PENDING:
            if (
                self.context_addressable
                or self.verification_delivered
                or not self.verification_message_id
            ):
                raise ValueError(
                    "IMActivationResult pending verification requires the posted "
                    "greeting's message id without task addressability or "
                    "delivered verification"
                )
            return self
        if (
            self.context_addressable
            or self.verification_delivered
            or not self.verification_error_type
            or not self.verification_error
        ):
            raise ValueError(
                "IMActivationResult verification failure requires a typed error "
                "without task addressability or delivered verification"
            )
        return self


class GatewaySessionLifecyclePort(Protocol):
    """Host-owned durable gateway lifecycle available to plugin operations."""

    def profiles(self) -> tuple[GatewayProfile, ...]: ...

    async def remove_profile(
        self, profile_id: GatewayProfileId, *, operation_id: OperationId
    ) -> None: ...

    def profile_runtime(self, profile_id: GatewayProfileId) -> JsonObject: ...

    def sessions(
        self,
        *,
        platform: str | None = None,
        connection_name: str | None = None,
    ) -> tuple[GatewaySession, ...]: ...

    async def register_profile(
        self, profile: GatewayProfile, *, operation_id: OperationId
    ) -> None: ...

    async def register(
        self, session: GatewaySession, *, operation_id: OperationId
    ) -> None: ...

    async def remove(
        self, session_id: GatewaySessionId, *, operation_id: OperationId
    ) -> None: ...


class CommunicationIngressResult(BaseModel):
    """Observable routing result without a second provider-specific effect path."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: EndpointId
    route_count: int = Field(ge=0)
    submitted_effect_count: int = Field(ge=0, le=1)
    preserved: bool = False
    """The Instance accepted canonical custody before an authorized route existed."""


class InboundEventRefusalKind(enum.StrEnum):
    """Why ingress could not admit one inbound provider event."""

    INGRESS_POLICY = "ingress_policy"
    NO_PROVIDER_KEY = "no_provider_key"
    NO_CONTENT = "no_content"
    MALFORMED_RESPONSE = "malformed_response"
    RESPONSE_CONTRACT = "response_contract"
    UNKNOWN_REQUEST = "unknown_request"
    CONTEXT_REFUSED = "context_refused"
    DISCOVERY_PRESERVATION = "discovery_preservation"


class InboundEventRefused(ValueError):
    """One inbound provider event is inadmissible; nothing else is wrong.

    The one type that separates "this event cannot be admitted" from "the
    system is failing". Ingress raises it only where the event itself, or the
    Job's own answer to the Message it became, is the reason. The consumer of
    a live connection drops that event and keeps the connection; any other
    exception out of ingress fails the profile.
    """

    def __init__(
        self,
        kind: InboundEventRefusalKind,
        detail: str,
        *,
        request_reference: str = "",
        stated: bool = False,
    ) -> None:
        self.kind = kind
        self.detail = detail
        self.request_reference = request_reference
        # The refusal is stated already, and its Context cannot take a notice.
        self.stated = stated
        super().__init__(f"inbound event refused; kind={kind.value!r} {detail}")


class IMOperationPort(Protocol):
    def bound_account_permission_identity(
        self, *, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> IMAccountPermissionIdentity: ...

    def account_permission_identity(
        self,
        *,
        platform: str,
        profile: IMPluginProfileConfig,
        secrets: Mapping[str, str],
    ) -> IMAccountPermissionIdentity: ...

    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None:
        """Let the live bot write first to the person who set the profile up.

        ``person`` is the profile's recorded ``setup_principal``. ``None``
        means the adapter cannot: its provider does not let a bot write first.
        """
        ...

    def require_interaction_supported(
        self,
        *,
        endpoint_id: EndpointId,
        interaction: Interaction,
    ) -> None: ...

    async def disconnect(self, *, platform: str, name: str) -> JsonObject: ...

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus: ...

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus: ...

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus: ...

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus: ...

    def watch_setup_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]: ...

    def cancel_setup_session(self, session_id: str) -> IMSetupSessionStatus: ...

    async def cancel_setup_session_and_wait(
        self, session_id: str
    ) -> IMSetupSessionStatus: ...

    def get_setup_session(self, session_id: str) -> IMSetupSessionStatus: ...

    def get_setup_session_owner(self, session_id: str) -> IMProfileOwner: ...


class GatewaySpecSource(Protocol):
    def require_gateway_spec(self, platform: str) -> IMProviderSpec: ...

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]: ...


class IMRole(enum.Enum):
    USER = "user"
    AGENT = "agent"


class IMMessageFormat(enum.StrEnum):
    PLAIN = "plain"
    MARKDOWN = "markdown"
    HTML = "html"
    PLATFORM_NATIVE = "platform_native"


class IMMediaKind(enum.StrEnum):
    FILE = "file"
    IMAGE = "image"
    VOICE = "voice"
    VIDEO = "video"


class IMSendStatus(enum.StrEnum):
    SENT = "sent"
    QUEUED = "queued"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"


class IMActivationPhase(enum.StrEnum):
    SETUP_WAITING_FOR_USER_ACTION = "setup_waiting_for_user_action"
    SETUP_COMPLETED_RUNTIME_STARTING = "setup_completed_runtime_starting"
    SESSION_DISCOVERED = "session_discovered"
    TASK_ATTACHED = "task_attached"
    RUNTIME_UNAVAILABLE = "runtime_unavailable"


class IMActivationNextAction(enum.StrEnum):
    PRESENT_SETUP_INSTRUCTION = "present_setup_instruction"
    INSPECT_PROFILE_RUNTIME = "inspect_profile_runtime"
    ATTACH_SESSION = "attach_session"
    USE_ATTACHED_SESSION = "use_attached_session"
    AWAIT_VERIFICATION = "await_verification"
    RETRY_VERIFICATION = "retry_verification"
    # The greeting may have arrived and is not sent again; the person's own
    # message is what shows that the conversation works.
    ASK_PERSON_TO_WRITE = "ask_person_to_write"
    REPORT_RUNTIME_FAILURE = "report_runtime_failure"


class IMMessageRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    platform: str = ""
    connection_name: str = ""
    chat_id: str
    message_id: str = ""
    event_id: str = ""


class ResolvedMessageAttachment(BaseModel):
    """Volatile verified bytes resolved from one same-Job ResourceId."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    resource_id: ResourceId
    name: str
    content_type: MediaType
    content: bytes


class InboundMessageAttachment(BaseModel):
    """Volatile provider bytes awaiting owning-Job Resource registration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    content_type: MediaType
    content: bytes


class RefusedInboundItem(BaseModel):
    """One item of an inbound event the adapter refused alone.

    An attachment over the ingress limit, one the provider will not serve, or
    one that names no download location is refused by itself: the rest of the
    event is delivered, the provider cursor advances past it, and ingress
    states it to the Context the event is routed to. `reason` is written by
    the adapter and never carries a provider URL or credential.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class IMSendRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    chat_id: str
    text: str
    reply_to: IMMessageRef | None = None
    attachments: tuple[ResolvedMessageAttachment, ...] = ()
    format: IMMessageFormat = IMMessageFormat.PLAIN
    options: JsonObject = Field(default_factory=dict)
    idempotency_key: str = ""
    setup_person: str = ""

    def attachment_media_kinds(self) -> tuple[IMMediaKind, ...]:
        return tuple(_media_kind_for_attachment(item) for item in self.attachments)


class IMSendResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: IMSendStatus
    message_ref: IMMessageRef
    raw: object


def _media_kind_for_attachment(attachment: ResolvedMessageAttachment) -> IMMediaKind:
    content_type = (
        str(attachment.content_type).lower().split(";", maxsplit=1)[0].strip()
    )
    if content_type.startswith("image/"):
        return IMMediaKind.IMAGE
    if content_type.startswith("video/"):
        return IMMediaKind.VIDEO
    if content_type.startswith("audio/"):
        return IMMediaKind.VOICE
    return IMMediaKind.FILE


class IMChatType(enum.StrEnum):
    """Which kind of provider conversation one inbound event came from.

    ``UNKNOWN`` is a named value rather than an empty string so a provider that
    stops reporting the kind cannot be silently read as a private chat. Only
    ``GROUP`` can carry traffic the Agent was not addressed in.
    """

    DIRECT = "direct"
    GROUP = "group"
    UNKNOWN = "unknown"


class IMEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    source_account_identity: IMAccountPermissionIdentity | None = None
    """The consuming transport overwrites this with its authenticated account."""

    chat_id: str
    sender_id: str
    sender_name: str
    title: str = ""
    display_name: str = ""
    text: str
    attachments: tuple[InboundMessageAttachment, ...] = ()
    refused_items: tuple[RefusedInboundItem, ...] = ()
    role: IMRole = IMRole.USER
    raw: object
    topic_id: str = ""
    chat_type: IMChatType = IMChatType.UNKNOWN
    mentions_agent: bool | None = None
    """Whether this message names the Agent, as the provider itself encodes it.

    Only the adapter can answer this: the identity lives in the provider's own
    mention structure, not in the visible text, and it must be compared against
    the Agent's own account on that provider. ``None`` means the adapter could
    not determine it — for instance because the connection's own identity never
    resolved — and is read as addressed, so an unanswerable question never
    withholds a message from the Agent.
    """
    sender_email: str = ""
    message_id: str = ""
    event_id: str = ""
    timestamp_ms: int = 0
    reply_to_message_id: str = ""
    dedup_key: str = ""

    @property
    def provider_key(self) -> str:
        """The provider's own stable identity for this event, or empty.

        The one rule for "an inbound IM event has a provider key": the event
        id, else the deduplication key, else the message id. Ingress derives
        the event's idempotency from it, so a redelivery of the same provider
        event repeats it; an adapter that cannot state one for an event has
        nothing ingress can admit and does not emit the event.
        """

        return self.event_id or self.dedup_key or self.message_id


class CommittedIMIngressIntent(BaseModel):
    """Provider-normalized IM ingress parsed from one committed webhook."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connection_name: str
    event: IMEvent


class IMAdapter(Protocol):
    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    def events(self) -> AsyncIterator[IMEvent]: ...
    async def send(self, request: IMSendRequest) -> IMSendResult: ...


@runtime_checkable
class AcknowledgingIMAdapter(Protocol):
    """Transport progress requires its consumer's canonical disposition."""

    async def acknowledge(self, event: IMEvent) -> None: ...


@runtime_checkable
class InteractionRenderingAdapter(Protocol):
    """An adapter that renders neutral ``Interaction`` structures natively.

    Implementations convert the semantic ``Interaction`` into whatever
    platform-specific representation is appropriate (e.g. a Feishu card or a
    Telegram inline keyboard). The exact canonical request Message identity is
    supplied separately from the presentation model; interactive requests do
    not degrade into uncorrelated text. A choice always admits a free-text
    answer: an adapter that can draw a text input beside the options does, and
    one that cannot renders the options alone.
    """

    def require_interaction_supported(self, interaction: Interaction) -> None:
        """Reject an exact neutral interaction before any provider side effect."""

    async def send_interaction(
        self,
        chat_id: str,
        request_message_id: str,
        interaction: Interaction,
    ) -> IMSendResult: ...


class IMDirectConversation(BaseModel):
    """The direct conversation a bot opened by writing to a person first."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    chat_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)
    title: str = ""


@runtime_checkable
class SetupPersonGreetingAdapter(Protocol):
    """An adapter whose bot may write first to the person who set it up.

    ``person`` is that person's identity as the provider's setup recorded it;
    ``greet_setup_person`` raises when the provider refuses the send.
    """

    async def greet_setup_person(
        self, person: str, text: str, *, idempotency_key: str = ""
    ) -> IMDirectConversation | None: ...


@runtime_checkable
class TypingCapableAdapter(Protocol):
    """An adapter that can show a "bot is typing" indicator on a chat.

    The bridge calls ``begin_typing`` once an inbound message is delivered to an
    owner task (the task is now working); the adapter keeps the indicator alive
    until it sends a reply. Platforms without a typing API simply do not
    implement this protocol.
    """

    def begin_typing(self, chat_id: str) -> None: ...


class IMIngressMechanism(enum.StrEnum):
    WEBHOOK = "webhook"
    POLLING = "polling"
    LONG_LIVED_STREAM = "long_lived_stream"
    CRON = "cron"
    IMAP_IDLE = "imap_idle"
    FILE_WATCH = "file_watch"


class IMSetupMode(enum.StrEnum):
    CREDENTIAL = "credential"
    OAUTH = "oauth"
    QR = "qr"
    WEBSOCKET = "websocket"
    WEBHOOK = "webhook"
    PUBSUB = "pubsub"
    LOCAL_DAEMON = "local_daemon"
    LOCAL_DB = "local_db"
    IMAP_SMTP = "imap_smtp"


class IMCapability(enum.StrEnum):
    INBOUND_EVENTS = "inbound_events"
    OUTBOUND_SEND = "outbound_send"
    THREADS = "threads"
    INTERACTIVE_CARDS = "interactive_cards"


class IMDeliveryTransport(enum.StrEnum):
    ADAPTER = "adapter"
    LOCAL_LEDGER = "local_ledger"


class IMSetupField(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    label: LocalizedText
    required: bool = False
    secret: bool = False
    advanced: bool = False
    system_written: bool = False
    helper: LocalizedText = ""
    source_url: str = ""
    validation_hint: LocalizedText = ""


class IMSetupStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    detail: str
    url: str = ""


@dataclass(frozen=True)
class GatewayStartupAdapterContext:
    public_base_url: str
    ingress_queues: IngressQueuesConfigPort


@dataclass(frozen=True)
class GatewayRestoredAdapterContext:
    secret_resolver: SecretResolverPort
    public_base_url: str
    connection_name: str
    ingress_queues: IngressQueuesConfigPort


class IMSetupContract(BaseModel):
    model_config = ConfigDict(frozen=True)

    platform: str
    display_name: str
    setup_mode: IMSetupMode
    startup_supported: bool
    fields: tuple[IMSetupField, ...] = ()
    instructions: tuple[str, ...] = ()
    agent_guidance: tuple[str, ...] = ()
    setup_steps: tuple[IMSetupStep, ...] = ()
    credential_sources: tuple[IMCredentialSource, ...] = ()
    runtime_checks: tuple[IMRuntimeCheck, ...] = ()
    capabilities: tuple[IMCapability, ...] = ()
    supported_media: tuple[IMMediaKind, ...] = ()
    ingress_mechanisms: tuple[IMIngressMechanism, ...] = ()
    known_limitations: tuple[str, ...] = ()
    qr_flow: IMQRFlow | None = None
    post_connect: tuple[IMPostConnectStep, ...] = ()
    inbound_supported: bool = False
    outbound_supported: bool = False
    attachment_supported: bool = False
    reply_addressable: bool = False


class IMConfiguredProfileRow(BaseModel):
    """One configured IM profile as ``im.list_configured`` states it.

    The single contract between the provider that lists configured profiles
    and the tool that builds one handle per row: the provider constructs this
    model and the tool validates it, so neither side can state or expect a
    field the other does not. Every field is required because every field has
    exactly one producer:

    - ``platform``, ``name`` and ``scope`` are the effective owner-scoped
      configuration and the scope that supplies the profile;
    - ``status`` through ``guide`` are the committed runtime readiness of the
      profile;
    - ``ingress_mechanisms`` and the four capability flags are the platform's
      ``IMSetupContract``;
    - ``requires_user_first_message`` is true exactly when no session has been
      discovered for the profile, the fact activation reports as
      ``waiting_for_first_message``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)
    scope: OwnerScopeKind
    status: IMProfileStatus
    generation_id: str
    failure_stage: str
    last_error_type: str
    last_error: str
    guide: str
    ingress_mechanisms: tuple[IMIngressMechanism, ...]
    inbound_supported: StrictBool
    outbound_supported: StrictBool
    attachment_supported: StrictBool
    reply_addressable: StrictBool
    requires_user_first_message: StrictBool


class IMInteractiveLoginEventKind(enum.StrEnum):
    WAITING_FOR_SCAN = "waiting_for_scan"
    WAITING_FOR_BROWSER = "waiting_for_browser"
    CREDENTIALS_READY = "credentials_ready"
    EXPIRED = "expired"
    FAILED = "failed"


@dataclass(frozen=True)
class IMInteractiveLoginEvent:
    kind: IMInteractiveLoginEventKind
    fields: dict[str, str] = field(default_factory=dict, repr=False)
    # The provider session identity of the person who completed the login, when
    # the provider reports one: that person's direct conversation with the bot.
    setup_principal: str = ""
    account_identity: IMAccountPermissionIdentity | None = None
    authenticated_credential_fields: tuple[str, ...] = ()
    qr_content: str | None = None
    qr_artifact: str | None = None
    browser_challenge: IMBrowserSignInChallenge | None = None
    expire_at: int | None = None
    recovery_code: str = ""
    message: str = ""


class IMConnectivityLevel(enum.StrEnum):
    CREDENTIAL_VALID = "credential_valid"
    SCOPE_VERIFIED = "scope_verified"


class IMConnectivityProof(BaseModel):
    model_config = ConfigDict(frozen=True)

    level: IMConnectivityLevel
    summary: str
    account_identity: IMAccountPermissionIdentity | None = None
    authenticated_credential_fields: tuple[str, ...] = ()


type VerifyConnectivity = Callable[
    [dict[str, object]],
    Awaitable[Result[IMConnectivityProof, str]],
]


class IMCredentialSource(BaseModel):
    model_config = ConfigDict(frozen=True)

    field: str
    source: str
    secret: bool = False
    required: bool = False


class IMRuntimeCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    command: str
    expected: str
    required: bool = True


class IMQRFlow(BaseModel):
    model_config = ConfigDict(frozen=True)

    start_endpoint: str
    status_endpoint: str
    qr_content_field: str
    ready_state: str


class IMPostConnectStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    action: str
    expected_result: str


type BuildStartupAdapter = Callable[
    [dict[str, object], GatewayStartupAdapterContext], IMAdapter
]
type BuildRestoredAdapter = Callable[
    [dict[str, object], GatewayRestoredAdapterContext], IMAdapter
]
type PersistRuntimeConfig = Callable[[dict[str, object]], dict[str, object]]
type NormalizeSessionKey = Callable[[str], str]
type NeedsInteractiveLogin = Callable[[dict[str, object]], bool]
type RunSetupSession = Callable[
    [str, dict[str, object], str],
    AsyncIterator[IMInteractiveLoginEvent],
]


class IMAccountPermissionIdentity(BaseModel):
    """A provider's stable public principal and service, without credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    principal: str = Field(min_length=1)
    service: str = Field(min_length=1)


@runtime_checkable
class IMAccountIdentityAdapter(Protocol):
    @property
    def permission_identity(self) -> IMAccountPermissionIdentity: ...


type IMAccountIdentityResolver = Callable[
    [IMPluginProfileConfig, Mapping[str, str]], IMAccountPermissionIdentity
]


@dataclass(frozen=True)
class IMProviderSpec:
    platform: str
    connect_tool_name: str
    connect_description: str
    connect_signature: str
    delivery_policy: DeliveryPolicy
    permission_identity: IMAccountIdentityResolver | None = None
    supported_owner_scopes: frozenset[OwnerScopeKind] = frozenset()
    delivery_transport: IMDeliveryTransport = IMDeliveryTransport.ADAPTER
    delivery_supports_idempotency: bool = False
    capabilities: frozenset[IMCapability] = frozenset()
    supported_media: frozenset[IMMediaKind] = frozenset()
    ingress_mechanisms: frozenset[IMIngressMechanism] = frozenset()
    setup_hint: str = ""
    setup_mode: IMSetupMode = IMSetupMode.CREDENTIAL
    required_user_inputs: tuple[str, ...] = ()
    secret_inputs: tuple[str, ...] = ()
    user_instructions: tuple[str, ...] = ()
    agent_actions: tuple[str, ...] = ()
    first_message_instruction: str = "After setup is complete, send one message to the bot so the session can be discovered."
    setup_fields: tuple[IMSetupField, ...] = ()
    known_limitations: tuple[str, ...] = ()
    post_connect_discovery: str = (
        "Setup completes as soon as the server-side connectivity check passes. "
        "To bind a session for replies, have the user send the bot a message, "
        "then call profile.sessions() and send through the discovered handle."
    )
    status_probe: str = ""
    normalize_session_key: NormalizeSessionKey | None = None
    build_startup_adapter: BuildStartupAdapter | None = None
    build_restored_adapter: BuildRestoredAdapter | None = None
    persist_runtime_config: PersistRuntimeConfig | None = None
    needs_interactive_login: NeedsInteractiveLogin | None = None
    run_setup_session: RunSetupSession | None = None
    verify_connectivity: VerifyConnectivity | None = None
    instance_data_path: Path | None = None
