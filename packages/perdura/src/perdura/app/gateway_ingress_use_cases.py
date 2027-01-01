"""Single Application authority for normalized external Communication ingress."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from email.utils import formataddr
from functools import partial
from hashlib import sha256
from typing import NamedTuple, Protocol

from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message_name import MessageName
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.plugin.email import EmailAddress, EmailEvent
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    email_endpoint_id,
    im_session_endpoint_id,
    parse_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    CommunicationIngressResult,
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    GatewaySessionLifecyclePort,
    IMChatType,
    IMEvent,
    IMRole,
    InboundEventRefusalKind,
    InboundEventRefused,
    gateway_profile_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
    ChooseOneRequest,
    ChooseOneResponse,
    InteractionIntent,
    InteractionResponse,
)
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRuleLifetime,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.allow_once_answers import allowed_once_with_the_answer
from perdura.app.always_allow_settings import (
    AlwaysAllowSettings,
    saved_before_the_answer,
)
from perdura.app.authorization_review import (
    plan_ancestor_reviews,
    recorded_ancestor_digest,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.gateway_session_use_cases import (
    BackendGatewayCommandAccess,
    GatewaySessionUseCases,
)
from perdura.app.im_discovery_source import IMDiscoverySource, im_discovery_command_id
from perdura.app.im_ingress_envelope import (
    AnswerNotTaken,
    NormalizedIngressEnvelope,
)
from perdura.app.im_setup_conversation import bind_setup_conversation
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.reclaimed_workspace_reopening import deliver_to_workspace, reaching
from perdura.app.refused_inputs import RefusedInputKind, RefusedInputs
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.source_supervision import SupervisedSource, state_source_failure
from perdura.kernel.communication.card_queries import (
    approval_refusal,
    code_waits_on_card,
)
from perdura.kernel.communication.channel_commands import ADD_MEMBER, AddChannelMember
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.channel_rows import endpoint_row, is_member
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.interaction_rows import require_answer_is_current
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    arrived_post,
)
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageAddressing,
    MessageContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
    UnreachedAuthor,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
    bounded_source_text,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.permission_match import object_covers
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
)
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import ENDPOINT, MEMBERSHIP, MESSAGE, context_of
from perdura.kernel.instance.im_discovery import RESERVE_IM_DISCOVERY
from perdura.kernel.instance.im_discovery_models import (
    IMDiscoveryRecord,
    IMDiscoveryRefused,
    im_discovery_source_key,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.outbound_rows import (
    AwaitedPerson,
    activation_awaiting_person,
    delivered_message,
    latest_activation,
    send_under_way,
    sent_as,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, TypeAdapter, ValidationError

_INTERACTION_RESPONSE = TypeAdapter(InteractionResponse)


class _Submit(Protocol):
    async def __call__(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class CommunicationIngressRuntime(BackendGatewayCommandAccess, ContextReads, Protocol):
    def context_ids(self) -> tuple[ContextId, ...]: ...

    async def now(self, context_id: ContextId) -> ContextNow: ...

    def new_deadline(self) -> LocalDeadline: ...

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt: ...

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService: ...

    def instance_resource_service(self) -> ResourceApplicationService: ...

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

    async def submit_im_discovery_if_activation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None: ...


@dataclass(frozen=True)
class _IMDiscoveryAdmission:
    record: IMDiscoveryRecord
    context_id: ContextId
    envelope: NormalizedIngressEnvelope | None = None
    channel_id: ChannelId | None = None
    pending_operation: OperationId | None = None
    receipt: CommandCommitReceipt | None = None


class _Card(NamedTuple):
    """The approval an event answers, as its Context holds it now."""

    message_id: MessageId
    content: InteractionRequestContent
    request: ApprovalRequest
    answer: PostedCommunicationMessage | None
    asked_by_code: bool


class _Arrival(NamedTuple):
    """What an event answers in the Context it reaches, before it is there."""

    reply_to: MessageId | None
    card: _Card | None
    option: ChooseOneResponse | None = None


class _AnswerSource(NamedTuple):
    """Whether the sender may edit rules above this Context, and what stops it."""

    sender_owns_context: bool
    refusal: str | None


_CONTROL_COMMAND = "control_command"
_CONTROL_COMMAND_PREFIX = "/"


def ingress_rejection_reason(event: IMEvent) -> str | None:
    """Single Gateway ingress policy authority; `None` means accepted.

    It decides one question: whether a provider event may become a canonical
    Message at all. Applied identically at every ingress entry point (live
    provider events in `CommunicationIngressService.ingest_provider_event` and
    committed webhook replays in `CommittedWebhookIngressSaga`), so
    self-authored and control-command traffic reaches canonical Communication
    ingress through neither path.

    Whether an admitted Message wakes a Task is a different question with a
    different answer, decided once in `CommunicationIngressService.ingest` and
    carried as `MessageAddressing`. It used to be answered here too, through a
    group-mention rule that read `chat_type` — a field no adapter ever assigned
    — and matched `^@` against text neither provider encodes a mention in.
    """

    if event.role is IMRole.AGENT:
        return "self_authored"
    if event.text.strip().startswith(_CONTROL_COMMAND_PREFIX):
        return _CONTROL_COMMAND
    return None


def _provider_addressing(event: IMEvent) -> MessageAddressing:
    """What the provider's own framing says about who this message addresses.

    Only a group chat can carry traffic addressed to nobody in particular. A
    mention the adapter could not determine (`None`) reads as addressed, so an
    unanswerable question never withholds a message from the Agent.
    """

    if event.chat_type is not IMChatType.GROUP:
        return MessageAddressing.DIRECTED
    if event.mentions_agent is None or event.mentions_agent:
        return MessageAddressing.DIRECTED
    return MessageAddressing.AMBIENT


def _source_account(
    profile: GatewayProfile, event: IMEvent
) -> MessagingAccountPermissionObject | None:
    """The authenticated account that received this event, when it has one."""

    identity = event.source_account_identity
    if identity is None:
        return None
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=profile.owner,
        platform=profile.platform,
        profile_name=profile.connection_name,
        account_identity=identity.principal,
        service_identity=identity.service,
    )


def normalize_im_event(
    profile: GatewayProfile,
    event: IMEvent,
    *,
    occurred_at: OccurredAt,
) -> NormalizedIngressEnvelope:
    """Validate one provider event into the common immutable ingress contract.

    An event this cannot validate is refused with `InboundEventRefused`: the
    reason is the event, never the profile or the system that carried it.
    """

    rejection = ingress_rejection_reason(event)
    if rejection is not None:
        raise InboundEventRefused(
            InboundEventRefusalKind.INGRESS_POLICY,
            "normalize_im_event rejected by ingress policy; "
            f"reason={rejection!r} profile_id={profile.profile_id!r} "
            f"chat_id={event.chat_id!r}",
        )
    provider_key = event.provider_key
    if not provider_key:
        raise InboundEventRefused(
            InboundEventRefusalKind.NO_PROVIDER_KEY,
            "normalize_im_event requires event_id, dedup_key, or message_id; "
            f"profile_id={profile.profile_id!r} chat_id={event.chat_id!r}",
        )
    raw_identity = bytes(
        f"{profile.profile_id}\0{event.chat_id}\0{provider_key}",
        encoding="utf-8",
    )
    event_key = sha256(raw_identity).hexdigest()[:32]
    account = _source_account(profile, event)
    key = (
        IdempotencyKey(f"im-event:{event_key}")
        if account is None
        else im_discovery_source_key(
            account=account,
            profile_id=profile.profile_id,
            chat_id=event.chat_id,
            sender_id=event.sender_id,
            provider_key=provider_key,
        )
    )
    content, interaction_parent = _content(event)
    option = event.raw.get("selected_option") if isinstance(event.raw, dict) else None
    return NormalizedIngressEnvelope(
        profile=profile,
        endpoint_id=im_session_endpoint_id(
            profile.platform,
            profile.connection_name,
            event.chat_id,
        ),
        title=event.title.strip(),
        display_name=event.display_name.strip(),
        idempotency_key=key,
        source_account=account,
        content=content,
        unreached_author=None,
        attachments=event.attachments,
        refused_items=event.refused_items,
        provider_reply_to_message_id=event.reply_to_message_id or None,
        interaction_parent=interaction_parent,
        review_shown_rules=isinstance(event.raw, dict)
        and event.raw.get("review_shown_rules") is True,
        selected_option=option if isinstance(option, int) else None,
        occurred_at=occurred_at,
        provider_addressing=_provider_addressing(event),
    )


def normalize_email_event(
    profile: GatewayProfile,
    event: EmailEvent,
    *,
    occurred_at: OccurredAt,
) -> NormalizedIngressEnvelope:
    """Validate one watched mail into the same immutable ingress contract.

    The envelope is protocol-neutral, so email produces one of these rather
    than a second pipeline. Two things differ from IM and both are stated here
    rather than discovered downstream: identity is the stable account profile,
    folder, UIDVALIDITY and IMAP UID; and mail is
    always `DIRECTED`, because a mailbox has no ambient traffic — everything
    delivered into a watched folder was sent to this address.
    """

    sender = event.sender
    if sender is None:
        raise InboundEventRefused(InboundEventRefusalKind.NO_CONTENT, event.refusal)
    raw_identity = bytes(
        f"{profile.profile_id}\0{event.folder}\0{event.uidvalidity}\0{event.imap_uid}",
        encoding="utf-8",
    )
    event_key = sha256(raw_identity).hexdigest()[:32]
    return NormalizedIngressEnvelope(
        profile=profile,
        endpoint_id=email_endpoint_id(sender.address),
        idempotency_key=IdempotencyKey(f"email-event:{event_key}"),
        content=TextMessageContent(
            kind=MessageContentKind.TEXT, text=_watched_mail_text(event, sender)
        ),
        unreached_author=UnreachedAuthor(
            name=sender.address,
            way=f"open the mail with {_opening(event)} and "
            "await message.reply(body=...) on it",
        ),
        provider_reply_to_message_id=event.in_reply_to or None,
        occurred_at=occurred_at,
        provider_addressing=MessageAddressing.DIRECTED,
    )


def _opening(event: EmailEvent) -> str:
    return f"EmailHandle.open(folder={event.folder!r}, imap_uid={event.imap_uid!r})"


def _watched_mail_text(event: EmailEvent, sender: EmailAddress) -> str:
    """What a watched arrival says before anyone reads it: its header facts.

    The watch fetched no body and no attachment, so the text names the locator
    that reads them and whatever the header and BODYSTRUCTURE already gave.
    """

    def addresses(listed: tuple[EmailAddress, ...]) -> str:
        return ", ".join(
            formataddr((item.name, item.address)) if item.name else item.address
            for item in listed
        )

    lines = [
        f"Email in {event.folder}, imap_uid {event.imap_uid}; body not fetched.",
        f"Subject: {event.subject}",
        f"From: {addresses((sender,))}",
    ]
    if event.to:
        lines.append(f"To: {addresses(event.to)}")
    if event.cc:
        lines.append(f"Cc: {addresses(event.cc)}")
    if event.received_at:
        lines.append(f"Date: {event.received_at}")
    if event.size_bytes is not None:
        lines.append(f"Size: {event.size_bytes} bytes")
    lines.extend(
        f"Attachment {item.index}: {item.name or '(unnamed)'} ({item.content_type}, "
        f"{item.encoded_size_bytes} bytes encoded)"
        for item in event.attachments
    )
    lines.extend(f"Not readable: {what}" for what in event.unreadable)
    lines.append(
        f"Read: {_opening(event)}, then message.read() or message.download_attachment(index). "
        "Answer: message.reply(body=...) on the opened mail."
    )
    return "\n".join(lines)


class CommunicationIngressService:
    """Resolve, materialize, and commit every normalized provider event once."""

    def __init__(
        self,
        runtime: CommunicationIngressRuntime,
        *,
        approval_grants: HostApprovalGrants | None,
        always_allow: AlwaysAllowSettings | None,
        sessions: GatewaySessionLifecyclePort | None = None,
        owner_context_id: ContextId | None = None,
        workspaces: InboundWorkspaces | None = None,
        refused_inputs: RefusedInputs | None = None,
    ) -> None:
        self._runtime = runtime
        self._refused_inputs = refused_inputs
        self._approval_grants = approval_grants
        self._sessions = sessions
        self._owner_context_id = owner_context_id
        self._workspaces = workspaces
        self._always_allow = always_allow

    async def ingest_provider_event(
        self,
        profile: GatewayProfile,
        event: IMEvent,
        *,
        occurred_at: OccurredAt | None = None,
    ) -> CommunicationIngressResult | None:
        rejection = ingress_rejection_reason(event)
        if rejection is not None:
            # Refused with an observable reason, never a raised failure:
            # outbound-only, self, and control-command ingress must not crash
            # the connection that carried it. It is recorded here rather than
            # by the consumer because the reason exists only here.
            logger.info(
                "[gateway-ingress] refused by policy reason={!r} profile={!r} "
                "platform={!r} chat={!r} message={!r}",
                rejection,
                str(profile.profile_id),
                profile.platform,
                event.chat_id,
                event.message_id,
            )
            if rejection == _CONTROL_COMMAND:
                await self._state_refused_reply(profile, event)
            return None
        if event.source_account_identity is None:
            raise InboundEventRefused(
                InboundEventRefusalKind.DISCOVERY_PRESERVATION,
                "reason=authenticated_account_unavailable",
            )
        await self._bind_pending_setup_person(profile, event)
        envelope = normalize_im_event(
            profile,
            event,
            occurred_at=(
                self._runtime.command_time() if occurred_at is None else occurred_at
            ),
        )
        recorded_source = await self._runtime.read_instance_command_receipt(
            im_discovery_command_id(envelope.idempotency_key, RESERVE_IM_DISCOVERY)
        )
        if recorded_source is not None:
            # A provider retry remains the same admitted Source, including
            # after cancellation, consumption or rebinding. Only its owner
            # may resume partial registration or consume its original input.
            await self._retain_discovery(profile, event, envelope)
            for context_id in self._candidate_context_ids():
                await self.catch_up(context_id)
            return CommunicationIngressResult(
                endpoint_id=envelope.endpoint_id,
                route_count=0,
                submitted_effect_count=0,
                preserved=True,
            )
        behind: set[EndpointId] = set()
        for context_id in self._candidate_context_ids():
            behind |= await self.catch_up(context_id)
        if (
            envelope.endpoint_id in behind or await self._waits_for_a_send(envelope)
        ) and await self._kept_until_the_send_ends(profile, event, envelope):
            return CommunicationIngressResult(
                endpoint_id=envelope.endpoint_id,
                route_count=1,
                submitted_effect_count=0,
                preserved=True,
            )
        try:
            result = await self.ingest(envelope)
        except InboundEventRefused as refusal:
            if isinstance(envelope.content, InteractionResponseContent):
                raise await self._not_taken(envelope, refusal) from refusal.__cause__
            raise
        if (
            result.route_count == 0
            and envelope.source_account is not None
            and envelope.content is not None
        ):
            if isinstance(envelope.content, InteractionResponseContent):
                raise await self._not_taken(
                    envelope,
                    InboundEventRefused(
                        InboundEventRefusalKind.UNKNOWN_REQUEST,
                        "An unrouted interaction response has no authorized request",
                        request_reference=_request_reference(envelope),
                    ),
                )
            retained = await self._retain_discovery(profile, event, envelope)
            result = result.model_copy(update={"preserved": True})
            if retained is not None:
                # Binding can race with preserving the first message. The
                # Context observer covers the opposite ordering; this check
                # covers a binding whose notification preceded retention.
                for context_id in self._candidate_context_ids():
                    await self.catch_up(context_id)
        if result.route_count > 1:
            raise RuntimeError(
                "CommunicationIngressService route is ambiguous; "
                f"endpoint_id={result.endpoint_id!r} "
                f"route_count={result.route_count}"
            )
        if result.route_count == 0 and not result.preserved:
            # An accepted message with nowhere to go. The committed webhook
            # path already reports this as ENDPOINT_UNBOUND; the live path had
            # nothing, so the message simply stopped being anywhere.
            logger.warning(
                "[gateway-ingress] no destination endpoint={!r} profile={!r} "
                "platform={!r} idempotency_key={!r}",
                str(result.endpoint_id),
                str(profile.profile_id),
                profile.platform,
                str(envelope.idempotency_key),
            )
        return result

    async def _waits_for_a_send(self, envelope: NormalizedIngressEnvelope) -> bool:
        """Whether a message answers one whose send is not recorded yet.

        A button names its request itself, so its press waits for nothing.
        """

        if (
            envelope.provider_reply_to_message_id is None
            or envelope.content is None
            or isinstance(envelope.content, InteractionResponseContent)
        ):
            return False
        routes = await self._ingress_routes(
            envelope.endpoint_id, account=envelope.source_account
        )
        return len(routes) == 1 and await self._runtime.read(
            routes[0][0], lambda rows: _answers_a_send_under_way(rows, envelope)
        )

    async def _kept_until_the_send_ends(
        self,
        profile: GatewayProfile,
        event: IMEvent,
        envelope: NormalizedIngressEnvelope,
    ) -> bool:
        """Keep a message for `catch_up`; False when it has to go on as it is.

        The other chats of the connection go on meanwhile. What cannot be kept
        reaches the Agent now, without what it answers.
        """

        if envelope.source_account is None or isinstance(
            envelope.content, InteractionResponseContent
        ):
            return False
        try:
            await self._retain_discovery(profile, event, envelope, behind_a_send=True)
        except InboundEventRefused as refusal:
            logger.warning("[gateway-ingress] message not kept: {}", refusal.detail)
            return False
        # The send may have ended before the message was kept.
        for context_id in self._candidate_context_ids():
            await self.catch_up(context_id)
        return True

    async def _not_taken(
        self, envelope: NormalizedIngressEnvelope, refusal: InboundEventRefused
    ) -> AnswerNotTaken:
        """Say what the person who answered is told.

        Others may read the chat, so nothing of the request is repeated.
        """

        if refusal.kind is InboundEventRefusalKind.UNKNOWN_REQUEST:
            return AnswerNotTaken(
                refusal,
                told="Your answer was not taken: this card is no longer in use.",
            )
        routes = await self._ingress_routes(
            envelope.endpoint_id, account=envelope.source_account
        )
        answered = [
            await self._runtime.read(
                context_id, lambda rows: _is_answered(rows, envelope)
            )
            for context_id, _channel_id in routes
        ]
        return AnswerNotTaken(
            refusal,
            told="This request already has an answer."
            if any(answered)
            else "Your answer was not taken: this request is no longer open.",
        )

    async def _retain_discovery(
        self,
        profile: GatewayProfile,
        event: IMEvent,
        envelope: NormalizedIngressEnvelope,
        *,
        behind_a_send: bool = False,
    ) -> IMDiscoveryRecord | None:
        try:
            return await IMDiscoverySource(self._runtime).retain(
                profile, event, envelope, behind_a_send=behind_a_send
            )
        except IMDiscoveryRefused as refusal:
            raise InboundEventRefused(
                InboundEventRefusalKind.DISCOVERY_PRESERVATION,
                f"reason={refusal.kind.value}",
            ) from refusal

    async def catch_up(self, context_id: ContextId) -> set[EndpointId]:
        """Replay each kept source under the binding's admission boundary.

        Answers the chats whose messages still wait for a send of this Context.
        Each of them keeps its order: a later message waits behind an earlier.
        """

        behind: set[EndpointId] = set()
        for record in self._runtime.state.gateways.im_discoveries:
            header = record.header
            if (
                im_session_endpoint_id(
                    header.account.platform, header.account.profile_name, header.chat_id
                )
                in behind
            ):
                continue

            async def admit(
                record: IMDiscoveryRecord = record,
            ) -> tuple[_IMDiscoveryAdmission | None, ContextId | None]:
                return await self._admit_discovery(record, context_id, behind)

            async def deliver(
                admitted: _IMDiscoveryAdmission | None, _restored: ContextNow | None
            ) -> None:
                if admitted is None:
                    return
                await self._deliver_discovery(admitted)

            workspaces = self._workspaces
            if workspaces is None:
                admitted, _ = await admit()
                await deliver(admitted, None)
            else:
                await deliver_to_workspace(workspaces.hold, workspaces, admit, deliver)
        return behind

    async def _admit_discovery(
        self,
        previous: IMDiscoveryRecord,
        requested_context: ContextId,
        behind: set[EndpointId],
    ) -> tuple[_IMDiscoveryAdmission | None, ContextId | None]:
        record = next(
            (
                item
                for item in self._runtime.state.gateways.im_discoveries
                if item.header.source_key == previous.header.source_key
            ),
            None,
        )
        if record is None or record.packet_resource_id is None:
            return None, None
        source = IMDiscoverySource(self._runtime)
        header = record.header
        command_id = derive_ingress_command_id(header.source_key, POST_MESSAGE)
        receipts = []
        # A crash may leave the Context receipt ahead of the Instance index.
        # That receipt remains the destination even if a binding later changes.
        for candidate in self._runtime.context_ids():
            receipt = await self._runtime.read_command_receipt(candidate, command_id)
            if receipt is not None:
                receipts.append((candidate, receipt))
        if len(receipts) > 1:
            raise RuntimeError("An IM discovery source has multiple Context receipts")
        if receipts:
            destination, receipt = receipts[0]
            return _IMDiscoveryAdmission(
                record=record, context_id=destination, receipt=receipt
            ), destination
        if not await source.replay_available(record):
            return None, None
        endpoint_id = im_session_endpoint_id(
            header.account.platform, header.account.profile_name, header.chat_id
        )
        routes = await self._ingress_routes(endpoint_id, account=header.account)
        if len(routes) != 1 or routes[0][0] != requested_context:
            return None, None
        context_id, channel_id = routes[0]
        activation = await self._runtime.read(
            context_id,
            lambda rows: latest_activation(
                rows,
                platform=header.account.platform,
                name=header.account.profile_name,
                channel_id=channel_id,
                sender_id=header.sender_id,
            ),
        )
        if activation is not None and activation.outcome is OperationOutcome.CANCELLED:
            return None, None
        envelope = await source.read(record)
        if await self._runtime.read(
            context_id, lambda rows: _answers_a_send_under_way(rows, envelope)
        ):
            behind.add(endpoint_id)
            return None, None
        return _IMDiscoveryAdmission(
            record=record,
            context_id=context_id,
            envelope=envelope,
            channel_id=channel_id,
            pending_operation=(
                activation.operation_id
                if activation is not None and activation.outcome is None
                else None
            ),
        ), context_id

    async def _deliver_discovery(self, admitted: _IMDiscoveryAdmission) -> None:
        source = IMDiscoverySource(self._runtime)
        record = admitted.record
        command_id = derive_ingress_command_id(record.header.source_key, POST_MESSAGE)
        receipt = admitted.receipt
        context_id = admitted.context_id
        if receipt is not None:
            await source.consume(record, context_id, command_id, receipt.receipt)
            return
        envelope = admitted.envelope
        channel_id = admitted.channel_id
        if envelope is None or channel_id is None:
            raise ValueError("IM discovery admission lost its destination")
        try:
            await self._commit_with(
                envelope,
                context_id=context_id,
                channel_id=channel_id,
                pending_operation=admitted.pending_operation,
                submit=(
                    self._runtime.submit
                    if self._workspaces is None
                    else self._workspaces.submit_held
                ),
            )
        except InboundEventRefused:
            logger.warning(
                "[gateway-ingress] retained discovery refused by Context source={!r} context={!r}",
                str(record.header.source_key),
                str(context_id),
            )
            return
        receipt = await self._runtime.read_command_receipt(context_id, command_id)
        if receipt is not None:
            await source.consume(record, context_id, command_id, receipt.receipt)

    async def _bind_pending_setup_person(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        """Preserve the exact setup person's first message under recorded authority."""
        account = event.source_account_identity
        person_id = event.sender_id
        if event.chat_type is not IMChatType.DIRECT or not person_id or account is None:
            return
        waiting: list[tuple[ContextId, AwaitedPerson]] = []
        for context_id in self._candidate_context_ids():
            awaited = await self._runtime.read(
                context_id,
                lambda rows: activation_awaiting_person(
                    rows,
                    profile_id=profile.profile_id,
                    profile_owner=profile.owner,
                    platform=profile.platform,
                    account=account,
                    person_id=person_id,
                ),
            )
            if awaited is not None:
                waiting.append((context_id, awaited))
        if len(waiting) != 1:
            return
        context_id, awaited = waiting[0]
        await bind_setup_conversation(self._runtime, context_id, awaited, event.chat_id)

    async def ingest(
        self,
        envelope: NormalizedIngressEnvelope,
    ) -> CommunicationIngressResult:
        session_id = GatewaySessionId(str(envelope.endpoint_id))
        session = GatewaySession(
            session_id=session_id,
            profile_id=envelope.profile.profile_id,
            platform=envelope.profile.platform,
            connection_name=envelope.profile.connection_name,
            title=envelope.title,
            display_name=envelope.display_name,
        )
        session_lifecycle = self._sessions or GatewaySessionUseCases(self._runtime)
        await session_lifecycle.register(
            session,
            operation_id=OperationId(
                f"communication-ingress:{envelope.idempotency_key}:discover"
            ),
        )
        routes = await self._ingress_routes(
            envelope.endpoint_id, account=envelope.source_account
        )
        if len(routes) != 1:
            return CommunicationIngressResult(
                endpoint_id=envelope.endpoint_id,
                route_count=len(routes),
                submitted_effect_count=0,
            )
        context_id, channel_id = routes[0]
        return await self._commit(
            envelope, context_id=context_id, channel_id=channel_id
        )

    async def ingest_bound(
        self,
        envelope: NormalizedIngressEnvelope,
        *,
        context_id: ContextId,
        channel_id: ChannelId,
    ) -> CommunicationIngressResult:
        """Commit one envelope whose destination the caller already resolved.

        IM computes a destination from Channel membership, because an IM
        Endpoint is the conversation. Email cannot: a folder subscription is
        not a conversation, and the sender is the author, not the routing key.
        So the two protocols answer "where does this go" differently and share
        this one commit path, rather than sharing a rule that fits one of them.

        Unlike IM, the correspondent may be entirely new here, so the Endpoint
        and its membership are established before the Message is posted — the
        same provisioning outbound mail already performs for its recipients.
        """

        message_id = derive_message_id(
            derive_ingress_command_id(envelope.idempotency_key, POST_MESSAGE), 0
        )
        if await self._runtime.read(context_id, lambda rows: _posted(rows, message_id)):
            return CommunicationIngressResult(
                endpoint_id=envelope.endpoint_id,
                route_count=1,
                submitted_effect_count=0,
            )
        await self._ensure_correspondent(
            envelope, context_id=context_id, channel_id=channel_id
        )
        return await self._commit(
            envelope,
            context_id=context_id,
            channel_id=channel_id,
        )

    async def _ensure_correspondent(
        self,
        envelope: NormalizedIngressEnvelope,
        *,
        context_id: ContextId,
        channel_id: ChannelId,
    ) -> None:
        known, member = await self._runtime.read(
            context_id,
            lambda rows: (
                rows.get(ENDPOINT, str(envelope.endpoint_id)) is not None,
                is_member(rows, channel_id, envelope.endpoint_id),
            ),
        )
        if not known:
            await self._submit_ingress_command(
                context_id,
                envelope,
                REGISTER_ENDPOINT,
                lambda _command_id, message_id: RegisterEndpoint(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=envelope.endpoint_id,
                        descriptor=EmailEndpointDescriptor(
                            kind=EndpointKind.EMAIL,
                            mailbox_address=_mailbox_address(envelope.endpoint_id),
                        ),
                    ),
                    message_id=message_id,
                    occurred_at=envelope.occurred_at,
                ),
            )
        if not member:
            await self._submit_ingress_command(
                context_id,
                envelope,
                ADD_MEMBER,
                lambda _command_id, message_id: AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=envelope.endpoint_id,
                    message_id=message_id,
                    occurred_at=envelope.occurred_at,
                ),
            )

    def _candidate_context_ids(self) -> tuple[ContextId, ...]:
        return (
            (self._owner_context_id,)
            if self._owner_context_id is not None
            else self._runtime.context_ids()
        )

    async def source_contexts(self, profile: GatewayProfile) -> tuple[ContextId, ...]:
        """Every Context an IM connection routes to that can be read now.

        That is each Context with a channel membership on one of the
        connection's endpoints, and the owning Context of a Context-scoped
        connection, which activated it even before its first message.
        """

        found: list[ContextId] = []
        if self._owner_context_id is not None:
            found.append(self._owner_context_id)
        for context_id in self._candidate_context_ids():
            if context_id in found:
                continue
            try:
                routed = await self._runtime.read(
                    context_id,
                    lambda rows: any(
                        _endpoint_of(membership.endpoint_id, profile)
                        for membership in rows.all(MEMBERSHIP)
                    ),
                )
            except Exception as error:
                logger.opt(exception=error).warning(
                    "[gateway-ingress] the routes of a Context could not be read "
                    "context_id={}",
                    context_id,
                )
                continue
            if routed:
                found.append(context_id)
        return tuple(found)

    def source(self, profile: GatewayProfile) -> SupervisedSource:
        """An IM connection as the Contexts it routes to hear of it."""

        return SupervisedSource(
            self._runtime,
            SourceIdentity(
                kind=SourceKind.IM,
                platform=profile.platform,
                name=profile.connection_name,
            ),
            routed=partial(self.source_contexts, profile),
            possible=self._candidate_context_ids,
        )

    async def _ingress_routes(
        self,
        endpoint_id: EndpointId,
        *,
        account: MessagingAccountPermissionObject | None = None,
    ) -> tuple[tuple[ContextId, ChannelId], ...]:
        routes = []
        candidates = (
            self._runtime.context_ids()
            if account is not None
            else self._candidate_context_ids()
        )
        for context_id in candidates:
            channels = await self._runtime.read(
                context_id, lambda rows: _routed_channels(rows, endpoint_id, account)
            )
            routes.extend((context_id, channel_id) for channel_id in channels)
        return tuple(routes)

    async def _submit_ingress_command(
        self,
        context_id: ContextId,
        envelope: NormalizedIngressEnvelope,
        name: CommandName,
        build: Callable[[CommandId, MessageId], BaseModel],
    ) -> None:
        """Submit one provisioning Command whose identity derives from the mail."""

        command_id = derive_ingress_command_id(envelope.idempotency_key, name)
        await self._runtime.submit(
            context_id,
            Command(
                command_id=command_id,
                name=name,
                data=build(command_id, derive_message_id(command_id, 0)),
            ),
            deadline=self._runtime.new_deadline(),
        )

    async def _commit(
        self,
        envelope: NormalizedIngressEnvelope,
        *,
        context_id: ContextId,
        channel_id: ChannelId,
        pending_operation: OperationId | None = None,
    ) -> CommunicationIngressResult:
        workspaces = self._workspaces
        if workspaces is None:
            return await self._commit_with(
                envelope,
                context_id=context_id,
                channel_id=channel_id,
                pending_operation=pending_operation,
                submit=self._runtime.submit,
            )

        async def deliver(
            _admitted: None, _restored: ContextNow | None
        ) -> CommunicationIngressResult:
            return await self._commit_with(
                envelope,
                context_id=context_id,
                channel_id=channel_id,
                pending_operation=pending_operation,
                submit=workspaces.submit_held,
            )

        # The one delivery entry: a workspace Perdura reclaimed is restored and
        # the message committed under the same hold, so the reclaim cannot
        # close it again between the two.
        return await deliver_to_workspace(
            workspaces.hold,
            workspaces,
            lambda: reaching(None, context_id),
            deliver,
        )

    async def _commit_with(
        self,
        envelope: NormalizedIngressEnvelope,
        *,
        context_id: ContextId,
        channel_id: ChannelId,
        pending_operation: OperationId | None,
        submit: _Submit,
    ) -> CommunicationIngressResult:
        await self._state_refused_items(envelope, context_id=context_id, submit=submit)
        if envelope.content is None:
            return CommunicationIngressResult(
                endpoint_id=envelope.endpoint_id,
                route_count=1,
                submitted_effect_count=0,
            )
        message_id = derive_message_id(
            derive_ingress_command_id(envelope.idempotency_key, POST_MESSAGE), 0
        )
        arrival = await self._runtime.read(
            context_id,
            lambda rows: (
                None if _posted(rows, message_id) else _arrival(rows, envelope)
            ),
        )
        if arrival is None:
            return CommunicationIngressResult(
                endpoint_id=envelope.endpoint_id,
                route_count=1,
                submitted_effect_count=0,
            )
        reply_to, card, option = arrival
        addressing = _addressing(envelope, reply_to)
        content = envelope.content
        if option is not None and isinstance(content, InteractionResponseContent):
            content = content.model_copy(update={"response": option})
        always_entries: tuple[AlwaysAllowEntry, ...] = ()
        once_entries: tuple[AlwaysAllowEntry, ...] = ()
        request_epoch = 0
        if isinstance(content, InteractionResponseContent) and isinstance(
            content.response, ApprovalResponse
        ):
            if card is None or envelope.attachments:
                raise InboundEventRefused(
                    InboundEventRefusalKind.MALFORMED_RESPONSE,
                    "An approval response requires its canonical approval request and no attachments",
                    request_reference=_request_reference(envelope),
                )
            request = card.request
            response = content.response
            if envelope.review_shown_rules:
                command_id = derive_ingress_command_id(
                    envelope.idempotency_key, RESOLVE_INTERACTION
                )
                answered = card.answer
                if (
                    answered is not None
                    and answered.message_id == derive_message_id(command_id, 0)
                    and isinstance(answered.content, InteractionResponseContent)
                    and isinstance(answered.content.response, ApprovalResponse)
                    and answered.content.response.decision is ApprovalDecision.ALWAYS
                    and answered.content.response.rule_changes
                ):
                    response = answered.content.response
                else:
                    response = await _shown_rule_review(
                        request, response, self._runtime.now
                    )
                content = content.model_copy(update={"response": response})
            try:
                sandbox_entries = request.sandbox_entries_for(response)
            except ValueError as error:
                raise InboundEventRefused(
                    InboundEventRefusalKind.MALFORMED_RESPONSE,
                    str(error),
                    request_reference=_request_reference(envelope),
                ) from error
            if (
                response.decision is ApprovalDecision.APPROVE
                and not card.asked_by_code
                and card.content.subscription_id is None
            ):
                # A call of code reads its own card's answer from the rows.
                once_entries = sandbox_entries
                request_epoch = request.goal_epoch
            if response.decision is ApprovalDecision.ALWAYS and card.answer is None:
                # A redelivered answer brings back no entry removed since.
                always_entries = sandbox_entries
            command_id = derive_ingress_command_id(
                envelope.idempotency_key, RESOLVE_INTERACTION
            )
            command = Command(
                command_id=command_id,
                name=RESOLVE_INTERACTION,
                data=ResolveInteraction(
                    context_id=context_id,
                    run_id=card.content.run_id,
                    channel_id=channel_id,
                    sender_endpoint_id=envelope.endpoint_id,
                    request_message_id=card.message_id,
                    response_message_id=derive_message_id(command_id, 0),
                    response=content.response,
                    policy_message_ids=tuple(
                        derive_message_id(command_id, index + 1)
                        for index in range(len(request.permissions))
                    ),
                    secret_bindings=(),
                    occurred_at=envelope.occurred_at,
                ),
            )
        else:
            attachments = await self._register_attachments(context_id, envelope)
            command_id = derive_ingress_command_id(
                envelope.idempotency_key, POST_MESSAGE
            )
            command = Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=arrived_post(
                    derive_message_id(command_id, 0),
                    channel_id=channel_id,
                    sender=envelope.endpoint_id,
                    says=content,
                    at=envelope.occurred_at,
                    unreached_author=envelope.unreached_author,
                    reply_to=reply_to,
                    attachments=attachments,
                    addressing=addressing,
                ),
            )
        planned: tuple = ()
        try:
            if pending_operation is None and isinstance(
                command.data, ResolveInteraction
            ):
                answer = command.data
                source = await self._runtime.read(
                    context_id, lambda rows: _answer_source(rows, answer, card)
                )
                if (
                    card is not None
                    and isinstance(answer.response, ApprovalResponse)
                    and answer.response.rule_changes
                    and source.sender_owns_context
                ):

                    async def applied_digest(
                        writer_id: ContextId, command_id: CommandId
                    ) -> str | None:
                        receipt = await self._runtime.read_command_receipt(
                            writer_id, command_id
                        )
                        return await recorded_ancestor_digest(
                            receipt,
                            command_id=command_id,
                            writer_id=writer_id,
                            get_message=lambda message_id: self._runtime.get_message(
                                writer_id, message_id
                            ),
                        )

                    planned = await plan_ancestor_reviews(
                        requesting_id=context_id,
                        source_refusal=source.refusal,
                        request=card.request,
                        response=answer.response,
                        sender_endpoint_id=envelope.endpoint_id,
                        request_message_id=answer.request_message_id,
                        response_message_id=answer.response_message_id,
                        occurred_at=envelope.occurred_at,
                        now=self._runtime.now,
                        subscription_id=card.content.subscription_id,
                        applied_digest=applied_digest,
                    )

            async def recorded() -> bool:
                receipt = await self._runtime.read_command_receipt(
                    context_id, command.command_id
                )
                return receipt is not None

            async with self._allowed_once(
                context_id, request_epoch, card, once_entries, recorded
            ):
                if pending_operation is not None:
                    committed = (
                        await self._runtime.submit_im_discovery_if_activation_pending(
                            context_id,
                            pending_operation,
                            command,
                            deadline=self._runtime.new_deadline(),
                        )
                    )
                    if committed is None:
                        return CommunicationIngressResult(
                            endpoint_id=envelope.endpoint_id,
                            route_count=1,
                            submitted_effect_count=0,
                        )
                elif always_entries:
                    always_allow = self._always_allow
                    if always_allow is None:
                        raise RuntimeError(
                            "An answer that allows for good requires the Settings it is saved in"
                        )

                    async with saved_before_the_answer(
                        always_allow,
                        always_entries,
                        seed=str(derive_message_id(command.command_id, 0)),
                        recorded=recorded,
                    ):
                        await submit(
                            context_id,
                            command,
                            deadline=self._runtime.new_deadline(),
                        )
                else:
                    await submit(
                        context_id,
                        command,
                        deadline=self._runtime.new_deadline(),
                    )
            for writer_id, ancestor in planned:
                await submit(
                    writer_id,
                    ancestor,
                    deadline=self._runtime.new_deadline(),
                )
        except (CommunicationTransitionError, ContextCommandRefused) as error:
            # A refused Message or answer leaves its Context available. Other
            # submit failures still belong to the writer or its store.
            raise InboundEventRefused(
                InboundEventRefusalKind.CONTEXT_REFUSED,
                f"context_id={context_id!r} channel_id={channel_id!r} error={error}",
                request_reference=_request_reference(envelope),
            ) from error
        except ContextRuntimeUnavailableError as error:
            if error.failure is not ContextOwnerFailure.RECORDS_INVALID:
                raise
            # A damaged row stays damaged: only this Context's messages are
            # refused, and the connection goes on for every other one.
            if self._refused_inputs is not None:
                self._refused_inputs.refused(
                    context_id,
                    RefusedInputKind.MESSAGE,
                    f"A message from {_channel_name(envelope)} was not taken.",
                    error,
                )
            raise InboundEventRefused(
                InboundEventRefusalKind.CONTEXT_REFUSED,
                error.agent_sentence,
                request_reference=_request_reference(envelope),
                stated=True,
            ) from error
        return CommunicationIngressResult(
            endpoint_id=envelope.endpoint_id,
            route_count=1,
            submitted_effect_count=1,
        )

    def _allowed_once(
        self,
        context_id: ContextId,
        goal_epoch: int,
        card: _Card | None,
        entries: tuple[AlwaysAllowEntry, ...],
        recorded: Callable[[], Awaitable[bool]],
    ) -> AbstractAsyncContextManager[None]:
        if card is None or not entries:
            return nullcontext()
        if self._approval_grants is None:
            raise RuntimeError(
                "Sandbox approval ingress requires the Host's approval grants"
            )
        return allowed_once_with_the_answer(
            self._approval_grants,
            context_id,
            goal_epoch,
            request_message_id=card.message_id,
            entries=entries,
            recorded=recorded,
        )

    async def _state_refused_reply(
        self, profile: GatewayProfile, event: IMEvent
    ) -> None:
        """Tell the Context whose message a refused command answered.

        It is told under the rule that routes an ordinary message: the account
        that received the reply must be the one the chat was attached with.
        """

        account = _source_account(profile, event)
        reply_to = event.reply_to_message_id
        if account is None or not reply_to or not event.provider_key:
            return
        endpoint_id = im_session_endpoint_id(
            profile.platform, profile.connection_name, event.chat_id
        )
        for context_id, _channel_id in await self._ingress_routes(
            endpoint_id, account=account
        ):
            answered = await self._runtime.read(
                context_id, lambda rows: delivered_message(rows, endpoint_id, reply_to)
            )
            if answered is None:
                continue
            await state_source_failure(
                self._runtime,
                context_id=context_id,
                source=SourceIdentity(
                    kind=SourceKind.IM,
                    platform=profile.platform,
                    name=profile.connection_name,
                ),
                handling=SourceHandling.ITEM_REFUSED,
                occurrence=f"{endpoint_id}:{event.provider_key}",
                item=f"reply to your message {answered}",
                reason=(
                    'It begins with "/", so it was read as a command and not '
                    "delivered. A reply that begins with other text arrives."
                ),
            )

    async def _state_refused_items(
        self,
        envelope: NormalizedIngressEnvelope,
        *,
        context_id: ContextId,
        submit: _Submit,
    ) -> None:
        """State each item the adapter refused alone to the routed Context.

        Committed before the Message, under identities derived from the event,
        so a redelivered event states each refusal once.
        """

        source = SourceIdentity(
            kind=SourceKind.IM,
            platform=envelope.profile.platform,
            name=envelope.profile.connection_name,
        )
        for index, refused in enumerate(envelope.refused_items):
            command_id = derive_ingress_command_id(
                envelope.idempotency_key,
                CommandName(f"{RECORD_SOURCE_FAILURE}:{index}"),
            )
            await submit(
                context_id,
                Command(
                    command_id=command_id,
                    name=RECORD_SOURCE_FAILURE,
                    data=RecordSourceFailure(
                        owner_context_id=context_id,
                        source=source,
                        handling=SourceHandling.ITEM_REFUSED,
                        item=bounded_source_text(refused.name, 200),
                        reason=bounded_source_text(refused.reason),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=envelope.occurred_at,
                    ),
                ),
                deadline=self._runtime.new_deadline(),
            )

    async def _register_attachments(
        self,
        context_id: ContextId,
        envelope: NormalizedIngressEnvelope,
    ) -> tuple[ResourceAttachment, ...]:
        if not envelope.attachments:
            return ()
        service = self._runtime.context_resource_service(context_id)
        records: list[ResourceAttachment] = []
        for index, attachment in enumerate(envelope.attachments):
            resource_id = await service.register(
                idempotency_key=IdempotencyKey(
                    f"communication-media:{envelope.idempotency_key}:{index}"
                ),
                data=attachment.content,
                media_type=attachment.content_type,
                occurred_at=envelope.occurred_at,
            )
            records.append(
                ResourceAttachment(resource_id=resource_id, name=attachment.name)
            )
        return tuple(records)


def _posted(rows: RowReader, message_id: MessageId) -> bool:
    return rows.get(MESSAGE, str(message_id)) is not None


def _arrival(rows: RowReader, envelope: NormalizedIngressEnvelope) -> _Arrival:
    reply_to = _reply_to(rows, envelope)
    asked = None if reply_to is None else rows.get(MESSAGE, str(reply_to))
    if (
        asked is None
        or not isinstance(asked.content, InteractionRequestContent)
        or not isinstance(asked.content.request, ApprovalRequest)
    ):
        return _Arrival(reply_to, None, _pressed_option(envelope, asked))
    return _Arrival(
        reply_to,
        _Card(
            message_id=asked.message_id,
            content=asked.content,
            request=asked.content.request,
            answer=response_to(rows, asked.message_id),
            asked_by_code=code_waits_on_card(rows, asked.message_id),
        ),
    )


def _pressed_option(
    envelope: NormalizedIngressEnvelope, asked: PostedCommunicationMessage | None
) -> ChooseOneResponse | None:
    """The option a button names by its number, read from the stored request."""

    number = envelope.selected_option
    if number is None:
        return None
    request = (
        asked.content.request
        if asked is not None and isinstance(asked.content, InteractionRequestContent)
        else None
    )
    if not isinstance(request, ChooseOneRequest) or number >= len(request.options):
        raise InboundEventRefused(
            InboundEventRefusalKind.MALFORMED_RESPONSE,
            f"The request has no option of this number; number={number}",
            request_reference=_request_reference(envelope),
        )
    return ChooseOneResponse(
        intent=InteractionIntent.CHOOSE_ONE,
        selected_value=request.options[number].value,
    )


def _is_answered(rows: RowReader, envelope: NormalizedIngressEnvelope) -> bool:
    parent = envelope.interaction_parent or _delivered_message_id(rows, envelope)
    return parent is not None and response_to(rows, parent) is not None


def _answers_a_send_under_way(
    rows: RowReader, envelope: NormalizedIngressEnvelope
) -> bool:
    """Whether the message it answers may be the one still being sent there."""

    return (
        envelope.provider_reply_to_message_id is not None
        and _delivered_message_id(rows, envelope) is None
        and send_under_way(rows, envelope.endpoint_id)
    )


def _answer_source(
    rows: ContextRows, answer: ResolveInteraction, card: _Card | None
) -> _AnswerSource:
    """Refuse an approval that cannot commit before a rule above is edited."""

    if isinstance(answer.response, ApprovalResponse):
        require_answer_is_current(rows, answer)
    descriptor = endpoint_row(rows, answer.sender_endpoint_id).endpoint.descriptor
    return _AnswerSource(
        sender_owns_context=isinstance(descriptor, ImEndpointDescriptor)
        and descriptor.owner_context_id == answer.context_id,
        refusal=None
        if card is None
        else approval_refusal(rows, context_of(rows), card.content, card.message_id),
    )


def _channel_name(envelope: NormalizedIngressEnvelope) -> str:
    """The conversation a message came from, without anything it says."""

    profile = envelope.profile
    named = clip_cell(envelope.title or envelope.display_name, 200)
    connection = f"the {profile.platform} connection {profile.connection_name!r}"
    return f"{named!r} on {connection}" if named else connection


def _routed_channels(
    rows: RowReader,
    endpoint_id: EndpointId,
    account: MessagingAccountPermissionObject | None,
) -> tuple[ChannelId, ...]:
    """The Channels of this Context that an event of the endpoint belongs in."""

    held = rows.get(ENDPOINT, str(endpoint_id))
    descriptor = None if held is None else held.endpoint.descriptor
    if (
        isinstance(descriptor, ImEndpointDescriptor)
        and descriptor.session is None
        and descriptor.setup_person
    ):
        return ()
    if account is not None and (
        not isinstance(descriptor, ImEndpointDescriptor)
        or descriptor.setup_account != account
        or descriptor.profile_owner != account.owner
        or descriptor.profile_id
        != gateway_profile_id(account.owner, account.platform, account.profile_name)
    ):
        return ()
    return tuple(
        membership.channel_id
        for membership in rows.where(MEMBERSHIP, "endpoint", str(endpoint_id))
    )


def _endpoint_of(endpoint_id: EndpointId, profile: GatewayProfile) -> bool:
    parsed = parse_endpoint_id(str(endpoint_id))
    return (
        parsed is not None
        and parsed.kind is EndpointKind.IM
        and parsed.platform == profile.platform
        and parsed.connection == profile.connection_name
    )


async def _shown_rule_review(
    request: ApprovalRequest,
    response: ApprovalResponse,
    now: Callable[[ContextId], Awaitable[ContextNow]],
) -> ApprovalResponse:
    """Translate the native card's explicit rule action into canonical edits."""
    if not request.blocks or not request.waits_for_decision or not request.allow_always:
        raise InboundEventRefused(
            InboundEventRefusalKind.MALFORMED_RESPONSE,
            "This request does not offer a continuing rule review",
        )
    changes: list[ApprovalRuleChange] = []
    writers: dict[ContextId, ContextNow] = {}
    for block in request.blocks:
        writer = writers.get(block.writer_context_id)
        if writer is None:
            writer = await now(block.writer_context_id)
            writers[block.writer_context_id] = writer
        rule = next(
            (
                rule
                for rule in writer.record.declarations.permissions.rules
                if rule.id == block.rule_id
            ),
            None,
        )
        if (
            rule is None
            or rule.owner_context_id != block.writer_context_id
            or rule.object != block.object
            or rule.level != block.level
            or rule.lifetime != block.lifetime
            or rule.goal_epoch != block.goal_epoch
        ):
            raise InboundEventRefused(
                InboundEventRefusalKind.MALFORMED_RESPONSE,
                "The recorded rule changed; review the current rule on its Dashboard card",
            )
        levels = tuple(
            requirement.level
            for permission in request.permissions
            for requirement in permission.requirements
            if requirement.object == block.object
        )
        covered = any(
            object_covers(block.object, requirement.object)
            for permission in request.permissions
            for requirement in permission.requirements
        )
        if not covered or (
            levels and all(level is PermissionLevel.NONE for level in levels)
        ):
            raise InboundEventRefused(
                InboundEventRefusalKind.MALFORMED_RESPONSE,
                "The shown rule has no requested positive permission",
            )
        changes.append(
            ApprovalRuleChange(
                rule_id=block.rule_id,
                writer_context_id=block.writer_context_id,
                expected_revision=writer.record.revision,
                level=PermissionLevel.READ_WRITE
                if PermissionLevel.READ_WRITE in levels
                else PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.CONTINUING,
                acknowledged_broader=block.broader,
            )
        )
    return response.model_copy(update={"rule_changes": tuple(changes)})


def _content(event: IMEvent) -> tuple[MessageContent | None, MessageId | None]:
    raw = event.raw if isinstance(event.raw, dict) else {}
    if raw.get("interaction_kind") == "interaction_response":
        # A response names its request by the canonical MessageId the card
        # carried, by the provider message it was given on, or by both.
        # `_reply_to` resolves and compares them.
        request_id = str(raw.get("request_message_id") or "").strip()
        response = raw.get("response")
        if not isinstance(response, dict) or not (
            request_id or event.reply_to_message_id
        ):
            raise InboundEventRefused(
                InboundEventRefusalKind.MALFORMED_RESPONSE,
                "normalize_im_event interaction response requires a typed "
                "response and its request, named by request_message_id or by "
                f"the provider message it answers; chat_id={event.chat_id!r}",
                request_reference=request_id,
            )
        try:
            validated_response = _INTERACTION_RESPONSE.validate_python(response)
        except ValidationError as error:
            raise InboundEventRefused(
                InboundEventRefusalKind.RESPONSE_CONTRACT,
                "normalize_im_event interaction response is outside the "
                f"response contract; chat_id={event.chat_id!r} "
                f"errors={error.error_count()}",
                request_reference=request_id or event.reply_to_message_id,
            ) from error
        if "review_shown_rules" in raw and (
            raw.get("review_shown_rules") is not True
            or not isinstance(validated_response, ApprovalResponse)
            or validated_response.decision is not ApprovalDecision.ALWAYS
            or validated_response.rule_changes
        ):
            raise InboundEventRefused(
                InboundEventRefusalKind.MALFORMED_RESPONSE,
                "A native rule review requires its explicit continuing action",
                request_reference=request_id or event.reply_to_message_id,
            )
        return (
            InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=validated_response,
            ),
            MessageId(request_id) if request_id else None,
        )
    if event.text.strip():
        return TextMessageContent(kind=MessageContentKind.TEXT, text=event.text), None
    if event.attachments:
        return (
            MediaMessageContent(
                kind=MessageContentKind.MEDIA,
                caption=event.text,
                media_type=str(event.attachments[0].content_type),
            ),
            None,
        )
    if event.refused_items:
        # Every item was refused alone; the refusals are what reaches the Context.
        return None, None
    raise InboundEventRefused(
        InboundEventRefusalKind.NO_CONTENT,
        f"normalize_im_event requires text or attachments; chat_id={event.chat_id!r}",
    )


def _mailbox_address(endpoint_id: EndpointId) -> str:
    """Recover the mailbox an email Endpoint identity was built from.

    `parse_endpoint_id` is the one place that knows how an Endpoint identity is
    spelled, so it is asked rather than the string being taken apart here.
    """

    parsed = parse_endpoint_id(str(endpoint_id))
    if parsed is None or parsed.kind is not EndpointKind.EMAIL:
        raise ValueError(
            "CommunicationIngressService: email ingress requires an email "
            f"Endpoint identity; endpoint_id={endpoint_id!r}"
        )
    return parsed.mailbox_address


def _addressing(
    envelope: NormalizedIngressEnvelope,
    reply_to: MessageId | None,
) -> MessageAddressing:
    """Decide once whether this Message wakes the Task that will receive it.

    The protocol already said what its own framing shows. The one fact it could
    not see is that the message replies to something the runtime itself sent,
    because that lives in the sends of this Context — and in every chat that
    is exactly how a person addresses an author without naming them again.
    """

    if envelope.provider_addressing is MessageAddressing.DIRECTED:
        return MessageAddressing.DIRECTED
    if reply_to is not None:
        return MessageAddressing.DIRECTED
    return MessageAddressing.AMBIENT


def _reply_to(
    rows: RowReader,
    envelope: NormalizedIngressEnvelope,
) -> MessageId | None:
    parent_id = envelope.interaction_parent or _delivered_message_id(rows, envelope)
    if not isinstance(envelope.content, InteractionResponseContent):
        return parent_id
    parent = None if parent_id is None else rows.get(MESSAGE, str(parent_id))
    pressed = envelope.provider_reply_to_message_id
    if (
        parent is None
        or not isinstance(parent.content, InteractionRequestContent)
        # The id in a button gives no right: its card went to this chat, as the
        # message that was pressed.
        or (
            pressed is not None
            and not sent_as(rows, parent.message_id, envelope.endpoint_id, pressed)
        )
    ):
        raise InboundEventRefused(
            InboundEventRefusalKind.UNKNOWN_REQUEST,
            "CommunicationIngressService interaction response names no "
            "interaction request of this Job; "
            f"endpoint_id={envelope.endpoint_id!r} message_id={parent_id!r}",
            request_reference=_request_reference(envelope),
        )
    return parent_id


def _request_reference(envelope: NormalizedIngressEnvelope) -> str:
    """How an interaction response named its request, or empty for any other."""

    if not isinstance(envelope.content, InteractionResponseContent):
        return ""
    return str(
        envelope.interaction_parent or envelope.provider_reply_to_message_id or ""
    )


def _delivered_message_id(
    rows: RowReader,
    envelope: NormalizedIngressEnvelope,
) -> MessageId | None:
    """The Message this Job delivered as the provider message the event names.

    The provider receipt of a send is the one place a provider message
    id meets a canonical MessageId, so a reply and a press on a card resolve
    their target here and nowhere else.
    """

    provider_reply = envelope.provider_reply_to_message_id
    if provider_reply is None:
        return None
    return delivered_message(rows, envelope.endpoint_id, provider_reply)


__all__ = [
    "CommunicationIngressRuntime",
    "CommunicationIngressService",
    "NormalizedIngressEnvelope",
    "ingress_rejection_reason",
    "normalize_im_event",
]
