"""Single Application authority for normalized external Communication ingress."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.utils import formataddr
from hashlib import sha256
from typing import Protocol

from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.channel import OperationCommunicationOrigin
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
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
    InteractionResponse,
)
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRuleLifetime,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.app.authorization_review import (
    plan_ancestor_reviews,
    recorded_ancestor_digest,
)
from perdura.app.gateway_session_use_cases import (
    BackendGatewayCommandAccess,
    GatewaySessionUseCases,
)
from perdura.app.im_discovery_source import IMDiscoverySource, im_discovery_command_id
from perdura.app.im_ingress_envelope import NormalizedIngressEnvelope
from perdura.app.im_setup_conversation import bind_setup_conversation
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.reclaimed_workspace_reopening import deliver_to_workspace, reaching
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.source_supervision import state_source_failure
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.channel_commands import ADD_MEMBER, AddChannelMember
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
    approval_answer_is_current,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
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
    TextMessageContent,
)
from perdura.kernel.communication.queries import interaction_response_for, message_by_id
from perdura.kernel.communication.reducer import CommunicationTransitionError
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
    bounded_source_text,
)
from perdura.kernel.context.permission_match import object_covers
from perdura.kernel.context.permissions import (
    GoalApprovalGrants,
    record_answer_grants,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import RECORD_REPLY_REFUSAL
from perdura.kernel.context.work.reply_refusal import (
    InboundReplyRefusalReason,
    RecordInboundReplyRefusal,
    bounded_reply_refusal_cause,
    derive_inbound_reply_refusal_command_id,
    inbound_reply_refusal_cause,
    inbound_reply_refusal_reason,
    ingest_failure_cause,
    waiting_owner_context_ids,
)
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.instance.im_discovery import RESERVE_IM_DISCOVERY
from perdura.kernel.instance.im_discovery_models import (
    IMDiscoveryRecord,
    IMDiscoveryRefused,
    im_discovery_source_key,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.kernel.operation.handle_terminal_command import handle_public_identity
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SubscriptionId,
)
from pydantic import BaseModel, TypeAdapter, ValidationError

_INTERACTION_RESPONSE = TypeAdapter(InteractionResponse)


class _Submit(Protocol):
    async def __call__(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class CommunicationIngressRuntime(BackendGatewayCommandAccess, Protocol):
    def context_ids(self) -> tuple[ContextId, ...]: ...

    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    def new_deadline(self) -> LocalDeadline: ...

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
        return "control_command"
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
    account = None
    if event.source_account_identity is not None:
        account = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=profile.owner,
            platform=profile.platform,
            profile_name=profile.connection_name,
            account_identity=event.source_account_identity.principal,
            service_identity=event.source_account_identity.service,
        )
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
        attachments=event.attachments,
        refused_items=event.refused_items,
        provider_reply_to_message_id=event.reply_to_message_id or None,
        interaction_parent=interaction_parent,
        review_shown_rules=isinstance(event.raw, dict)
        and event.raw.get("review_shown_rules") is True,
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

    raw_identity = bytes(
        f"{profile.profile_id}\0{event.folder}\0{event.uidvalidity}\0{event.imap_uid}",
        encoding="utf-8",
    )
    event_key = sha256(raw_identity).hexdigest()[:32]
    return NormalizedIngressEnvelope(
        profile=profile,
        endpoint_id=email_endpoint_id(event.sender.address),
        idempotency_key=IdempotencyKey(f"email-event:{event_key}"),
        content=TextMessageContent(
            kind=MessageContentKind.TEXT, text=_watched_mail_text(event)
        ),
        provider_reply_to_message_id=event.in_reply_to or None,
        occurred_at=occurred_at,
        provider_addressing=MessageAddressing.DIRECTED,
    )


def _watched_mail_text(event: EmailEvent) -> str:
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
        f"From: {addresses((event.sender,))}",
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
    lines.append(
        f"Read: EmailHandle.open(folder={event.folder!r}, imap_uid={event.imap_uid!r})"
        ", then message.get() or message.download_attachment(index)."
    )
    return "\n".join(lines)


class CommunicationIngressService:
    """Resolve, materialize, and commit every normalized provider event once."""

    def __init__(
        self,
        runtime: CommunicationIngressRuntime,
        *,
        goal_grants: GoalApprovalGrants | None,
        sessions: GatewaySessionLifecyclePort | None = None,
        owner_context_id: ContextId | None = None,
        workspaces: InboundWorkspaces | None = None,
        remember_always: Callable[[tuple[AlwaysAllowEntry, ...], str], Awaitable[None]]
        | None = None,
    ) -> None:
        self._runtime = runtime
        self._goal_grants = goal_grants
        self._sessions = sessions
        self._owner_context_id = owner_context_id
        self._workspaces = workspaces
        self._remember_always = remember_always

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
            await self.record_refused_reply_for_waiters(
                profile,
                event,
                reason=rejection,
                cause=inbound_reply_refusal_cause(rejection),
            )
            return None
        if event.source_account_identity is None:
            raise InboundEventRefused(
                InboundEventRefusalKind.DISCOVERY_PRESERVATION,
                "reason=authenticated_account_unavailable",
            )
        await self._bind_pending_setup_person(profile, event)
        try:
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
            for context_id in self._candidate_context_ids():
                await self.catch_up(context_id)
            result = await self.ingest(envelope)
            if (
                result.route_count == 0
                and envelope.source_account is not None
                and envelope.content is not None
            ):
                if isinstance(envelope.content, InteractionResponseContent):
                    raise InboundEventRefused(
                        InboundEventRefusalKind.UNKNOWN_REQUEST,
                        "An unrouted interaction response has no authorized request",
                    )
                retained = await self._retain_discovery(profile, event, envelope)
                result = result.model_copy(update={"preserved": True})
                if retained is not None:
                    # Binding can race with preserving the first message. The
                    # Context observer covers the opposite ordering; this check
                    # covers a binding whose notification preceded retention.
                    for context_id in self._candidate_context_ids():
                        await self.catch_up(context_id)
        except Exception as error:
            await self._try_record_refused_reply_for_waiters(
                profile,
                event,
                reason=InboundReplyRefusalReason.INGEST_FAILED.value,
                cause=ingest_failure_cause(error),
            )
            raise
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

    async def _retain_discovery(
        self,
        profile: GatewayProfile,
        event: IMEvent,
        envelope: NormalizedIngressEnvelope,
    ) -> IMDiscoveryRecord | None:
        try:
            return await IMDiscoverySource(self._runtime).retain(
                profile, event, envelope
            )
        except IMDiscoveryRefused as refusal:
            raise InboundEventRefused(
                InboundEventRefusalKind.DISCOVERY_PRESERVATION,
                f"reason={refusal.kind.value}",
            ) from refusal

    async def catch_up(self, context_id: ContextId) -> None:
        """Replay one canonical source under the binding's admission boundary."""
        for record in self._runtime.state.gateways.im_discoveries:

            async def admit(
                record: IMDiscoveryRecord = record,
            ) -> tuple[_IMDiscoveryAdmission | None, ContextId | None]:
                return await self._admit_discovery(record, context_id)

            async def deliver(
                admitted: _IMDiscoveryAdmission | None, _restored: ContextState | None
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

    async def _admit_discovery(
        self, previous: IMDiscoveryRecord, requested_context: ContextId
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
        state = await self._runtime.snapshot(context_id)
        activations = tuple(
            operation
            for operation in state.operations.operations
            if operation.request.name == IMOperation.ACTIVATION.value
            and isinstance(
                (identity := handle_public_identity(operation)), IMActivationIdentity
            )
            and identity.delivery is not None
            and identity.platform == header.account.platform
            and identity.name == header.account.profile_name
            and (
                identity.delivery.channel_id == str(channel_id)
                or (
                    identity.delivery.setup_person
                    and identity.delivery.setup_person == header.sender_id
                )
            )
        )
        activation = activations[-1] if activations else None
        if activation is not None and activation.outcome is OperationOutcome.CANCELLED:
            return None, None
        return _IMDiscoveryAdmission(
            record=record,
            context_id=context_id,
            envelope=source.read(record),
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
                receiving_run_id=None,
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
        if (
            event.chat_type is not IMChatType.DIRECT
            or not event.sender_id
            or event.source_account_identity is None
        ):
            return
        candidates = []
        for context_id in self._candidate_context_ids():
            state = await self._runtime.snapshot(context_id)
            for record in state.delivery.deliveries:
                target = record.provider_target
                if (
                    not isinstance(target, ImDeliveryTarget)
                    or not isinstance(target.binding, PreparedAccountDeliveryBinding)
                    or not target.setup_person
                    or target.setup_person != event.sender_id
                    or target.binding.account.account_identity
                    != event.source_account_identity.principal
                    or target.binding.account.service_identity
                    != event.source_account_identity.service
                    or target.profile_id != profile.profile_id
                    or target.profile_owner != profile.owner
                    or target.provider != profile.platform
                ):
                    continue
                waiting = []
                for operation in state.operations.operations:
                    if operation.outcome is not None:
                        continue
                    if operation.request.name == IMOperation.ACTIVATION.value:
                        identity = handle_public_identity(operation)
                        if (
                            isinstance(identity, IMActivationIdentity)
                            and identity.delivery is not None
                            and identity.delivery.message_id == record.message_id
                        ):
                            waiting.append(operation)
                    elif (
                        operation.request.name == IMOperation.ACTIVATE_FOR_CONTEXT.value
                    ):
                        # The queued send can run before its Handle submission. Its exact
                        # source operation already admitted this person and binding.
                        message = next(
                            (
                                message
                                for message in state.communication.messages
                                if message.message_id == record.message_id
                            ),
                            None,
                        )
                        if (
                            message is not None
                            and isinstance(message.origin, OperationCommunicationOrigin)
                            and message.origin.operation_id == operation.operation_id
                        ):
                            waiting.append(operation)
                if waiting:
                    candidates.append((state, waiting[0], target))
        owners = {state.record.context_id for state, _operation, _target in candidates}
        if len(owners) != 1:
            return
        state, operation, target = candidates[0]
        await bind_setup_conversation(
            self._runtime, state, operation, target, event.chat_id
        )

    async def record_refused_reply_for_waiters(
        self,
        profile: GatewayProfile,
        event: IMEvent,
        *,
        reason: str,
        cause: str,
        occurred_at: OccurredAt | None = None,
    ) -> int:
        """Mint one waiter-facing refusal fact per owner Task, or none.

        A refused inbound that is not a reply to a waited-on outbound stays a
        Host log. Ambiguous provider receipts raise, the same as commit.
        """

        provider_reply = event.reply_to_message_id or None
        provider_key = event.provider_key
        if provider_reply is None or not provider_key:
            return 0
        endpoint_id = im_session_endpoint_id(
            profile.platform,
            profile.connection_name,
            event.chat_id,
        )
        routes = await self._ingress_routes(endpoint_id)
        if len(routes) > 1:
            raise RuntimeError(
                "CommunicationIngressService route is ambiguous; "
                f"endpoint_id={endpoint_id!r} route_count={len(routes)}"
            )
        if not routes:
            return 0
        context_id, _channel_id = routes[0]
        state = await self._runtime.snapshot(context_id)
        outbound = _delivered_outbound_message_id(
            state,
            endpoint_id=endpoint_id,
            provider_reply=provider_reply,
        )
        if outbound is None:
            return 0
        owners = waiting_owner_context_ids(state.work, outbound)
        if not owners:
            return 0
        at = occurred_at if occurred_at is not None else self._runtime.command_time()
        event_key = sha256(
            bytes(
                f"{profile.profile_id}\0{event.chat_id}\0{provider_key}",
                encoding="utf-8",
            )
        ).hexdigest()[:32]
        refusal_reason = inbound_reply_refusal_reason(reason)
        bounded_cause = bounded_reply_refusal_cause(cause)
        submitted = 0
        for owner in owners:
            command_id = derive_inbound_reply_refusal_command_id(
                f"im-event:{event_key}",
                owner,
            )
            await self._runtime.submit(
                context_id,
                Command(
                    command_id=command_id,
                    name=RECORD_REPLY_REFUSAL,
                    data=RecordInboundReplyRefusal(
                        outbound_message_id=outbound,
                        owner_context_id=owner,
                        reason=refusal_reason,
                        cause=bounded_cause,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=at,
                    ),
                ),
                deadline=self._runtime.new_deadline(),
            )
            submitted += 1
        return submitted

    async def _try_record_refused_reply_for_waiters(
        self,
        profile: GatewayProfile,
        event: IMEvent,
        *,
        reason: str,
        cause: str,
        occurred_at: OccurredAt | None = None,
    ) -> None:
        try:
            await self.record_refused_reply_for_waiters(
                profile,
                event,
                reason=reason,
                cause=cause,
                occurred_at=occurred_at,
            )
        except Exception:
            logger.exception(
                "[gateway-ingress] failed to record waiter-facing refusal "
                "profile={!r} platform={!r} chat={!r} message={!r}",
                str(profile.profile_id),
                profile.platform,
                event.chat_id,
                event.message_id,
            )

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
        receiving_run_id: RunId | None = None,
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

        communication = (await self._runtime.snapshot(context_id)).communication
        message_id = derive_message_id(
            derive_ingress_command_id(envelope.idempotency_key, POST_MESSAGE), 0
        )
        if message_by_id(communication, message_id) is not None:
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
            receiving_run_id=receiving_run_id,
        )

    async def _ensure_correspondent(
        self,
        envelope: NormalizedIngressEnvelope,
        *,
        context_id: ContextId,
        channel_id: ChannelId,
    ) -> None:
        state = (await self._runtime.snapshot(context_id)).communication
        known = any(
            item.endpoint.endpoint_id == envelope.endpoint_id
            for item in state.endpoints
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
        state = (await self._runtime.snapshot(context_id)).communication
        if not state.is_member(channel_id, envelope.endpoint_id):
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
        """Every Context an IM connection routes to.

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
            state = await self._runtime.snapshot(context_id)
            if any(
                _endpoint_of(membership.endpoint_id, profile)
                for membership in state.communication.memberships
            ):
                found.append(context_id)
        return tuple(found)

    async def state_source(
        self,
        profile: GatewayProfile,
        context_ids: tuple[ContextId, ...],
        *,
        handling: SourceHandling,
        occurrence: str,
        reason: str = "",
    ) -> None:
        """Commit one supervision fact about an IM connection to each Context."""

        source = SourceIdentity(
            kind=SourceKind.IM,
            platform=profile.platform,
            name=profile.connection_name,
        )
        for context_id in context_ids:
            await state_source_failure(
                self._runtime,
                context_id=context_id,
                source=source,
                handling=handling,
                occurrence=f"{profile.profile_id}:{occurrence}",
                reason=reason,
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
            state = await self._runtime.snapshot(context_id)
            endpoint = next(
                (
                    row.endpoint
                    for row in state.communication.endpoints
                    if row.endpoint.endpoint_id == endpoint_id
                ),
                None,
            )
            if (
                endpoint is not None
                and isinstance(endpoint.descriptor, ImEndpointDescriptor)
                and endpoint.descriptor.session is None
                and endpoint.descriptor.setup_person
            ):
                continue
            if account is not None and (
                endpoint is None
                or not isinstance(endpoint.descriptor, ImEndpointDescriptor)
                or endpoint.descriptor.setup_account != account
                or endpoint.descriptor.profile_owner != account.owner
                or endpoint.descriptor.profile_id
                != gateway_profile_id(
                    account.owner, account.platform, account.profile_name
                )
            ):
                continue
            routes.extend(
                (context_id, membership.channel_id)
                for membership in state.communication.memberships
                if membership.endpoint_id == endpoint_id
            )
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
        receiving_run_id: RunId | None = None,
        pending_operation: OperationId | None = None,
    ) -> CommunicationIngressResult:
        workspaces = self._workspaces
        if workspaces is None:
            return await self._commit_with(
                envelope,
                context_id=context_id,
                channel_id=channel_id,
                receiving_run_id=receiving_run_id,
                pending_operation=pending_operation,
                submit=self._runtime.submit,
            )

        async def deliver(
            _admitted: None, _restored: ContextState | None
        ) -> CommunicationIngressResult:
            return await self._commit_with(
                envelope,
                context_id=context_id,
                channel_id=channel_id,
                receiving_run_id=receiving_run_id,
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
        receiving_run_id: RunId | None,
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
        context_state = await self._runtime.snapshot(context_id)
        message_id = derive_message_id(
            derive_ingress_command_id(envelope.idempotency_key, POST_MESSAGE), 0
        )
        if message_by_id(context_state.communication, message_id) is not None:
            return CommunicationIngressResult(
                endpoint_id=envelope.endpoint_id,
                route_count=1,
                submitted_effect_count=0,
            )
        reply_to = _reply_to(context_state, envelope)
        addressing = _addressing(envelope, reply_to)
        content = envelope.content
        goal_approval: (
            tuple[
                GoalApprovalGrants,
                int,
                tuple[AlwaysAllowEntry, ...],
                bool,
                SubscriptionId | None,
            ]
            | None
        ) = None
        if isinstance(content, InteractionResponseContent) and isinstance(
            content.response, ApprovalResponse
        ):
            request_message = (
                None
                if reply_to is None
                else message_by_id(context_state.communication, reply_to)
            )
            if (
                request_message is None
                or not isinstance(request_message.content, InteractionRequestContent)
                or not isinstance(request_message.content.request, ApprovalRequest)
                or envelope.attachments
            ):
                raise InboundEventRefused(
                    InboundEventRefusalKind.MALFORMED_RESPONSE,
                    "An approval response requires its canonical approval request and no attachments",
                    request_reference=_request_reference(envelope),
                )
            request = request_message.content.request
            response = content.response
            if envelope.review_shown_rules:
                command_id = derive_ingress_command_id(
                    envelope.idempotency_key, RESOLVE_INTERACTION
                )
                answered = interaction_response_for(
                    context_state.communication, request_message.message_id
                )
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
                        request, response, self._runtime.snapshot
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
            if sandbox_entries:
                grants = self._goal_grants
                if grants is None:
                    raise RuntimeError(
                        "Sandbox approval ingress requires the Host's task grant authority"
                    )
                goal_approval = (
                    grants,
                    request.goal_epoch,
                    sandbox_entries,
                    response.decision is ApprovalDecision.APPROVE,
                    request_message.content.subscription_id,
                )
            always_entries = (
                sandbox_entries if response.decision is ApprovalDecision.ALWAYS else ()
            )
            command_id = derive_ingress_command_id(
                envelope.idempotency_key, RESOLVE_INTERACTION
            )
            command = Command(
                command_id=command_id,
                name=RESOLVE_INTERACTION,
                data=ResolveInteraction(
                    context_id=context_id,
                    run_id=request_message.content.run_id,
                    channel_id=channel_id,
                    sender_endpoint_id=envelope.endpoint_id,
                    request_message_id=request_message.message_id,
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
            always_entries = ()
            attachments = await self._register_attachments(context_id, envelope)
            command_id = derive_ingress_command_id(
                envelope.idempotency_key, POST_MESSAGE
            )
            command = Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=channel_id,
                    sender_endpoint_id=envelope.endpoint_id,
                    content=content,
                    attachments=attachments,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=envelope.occurred_at,
                    reply_to=reply_to,
                    origin=None,
                    addressing=addressing,
                    receiving_run_id=receiving_run_id,
                ),
            )
        planned: tuple = ()
        try:
            if pending_operation is None and isinstance(
                command.data, ResolveInteraction
            ):
                if isinstance(command.data.response, ApprovalResponse):
                    approval_answer_is_current(command.data, context_state)
                descriptor = context_state.communication.endpoint(
                    envelope.endpoint_id
                ).endpoint.descriptor
                posted = message_by_id(
                    context_state.communication, command.data.request_message_id
                )
                card = (
                    posted.content.request
                    if posted is not None
                    and isinstance(posted.content, InteractionRequestContent)
                    else None
                )
                if (
                    isinstance(command.data.response, ApprovalResponse)
                    and command.data.response.rule_changes
                    and isinstance(descriptor, ImEndpointDescriptor)
                    and descriptor.owner_context_id == context_id
                    and isinstance(card, ApprovalRequest)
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
                        requesting=context_state,
                        request=card,
                        response=command.data.response,
                        sender_endpoint_id=envelope.endpoint_id,
                        request_message_id=command.data.request_message_id,
                        response_message_id=command.data.response_message_id,
                        occurred_at=envelope.occurred_at,
                        snapshot=self._runtime.snapshot,
                        run_id=command.data.run_id,
                        applied_digest=applied_digest,
                    )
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
        if goal_approval is not None and reply_to is not None:
            grants, epoch, entries, once, subscription = goal_approval
            record_answer_grants(
                grants,
                str(context_id),
                epoch,
                message_id=str(reply_to),
                once=once,
                entries=entries,
                subscription=None if subscription is None else str(subscription),
            )
        if always_entries and self._remember_always is not None:
            await self._remember_always(
                always_entries, str(derive_message_id(command.command_id, 0))
            )
        return CommunicationIngressResult(
            endpoint_id=envelope.endpoint_id,
            route_count=1,
            submitted_effect_count=1,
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
    snapshot: Callable[[ContextId], Awaitable[ContextState]],
) -> ApprovalResponse:
    """Translate the native card's explicit rule action into canonical edits."""
    if not request.blocks or not request.waits_for_decision or not request.allow_always:
        raise InboundEventRefused(
            InboundEventRefusalKind.MALFORMED_RESPONSE,
            "This request does not offer a continuing rule review",
        )
    changes: list[ApprovalRuleChange] = []
    writers: dict[ContextId, ContextState] = {}
    for block in request.blocks:
        writer = writers.get(block.writer_context_id)
        if writer is None:
            writer = await snapshot(block.writer_context_id)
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
        # A response names its request one of two ways: by the canonical
        # MessageId the card carried, or by the provider message it was given
        # on, which `_reply_to` resolves from the request's delivery receipt.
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
    because that lives in the Job's delivery records — and in every chat that
    is exactly how a person addresses an author without naming them again.
    """

    if envelope.provider_addressing is MessageAddressing.DIRECTED:
        return MessageAddressing.DIRECTED
    if reply_to is not None:
        return MessageAddressing.DIRECTED
    return MessageAddressing.AMBIENT


def _reply_to(
    state: ContextState,
    envelope: NormalizedIngressEnvelope,
) -> MessageId | None:
    parent_id = envelope.interaction_parent or _delivered_message_id(state, envelope)
    if not isinstance(envelope.content, InteractionResponseContent):
        return parent_id
    parent = next(
        (
            posted
            for posted in state.communication.messages
            if posted.message_id == parent_id
        ),
        None,
    )
    if parent is None or not isinstance(parent.content, InteractionRequestContent):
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
    state: ContextState,
    envelope: NormalizedIngressEnvelope,
) -> MessageId | None:
    """The Message this Job delivered as the provider message the event names.

    The delivery record's provider receipt is the one place a provider message
    id meets a canonical MessageId, so a reply and a press on a card resolve
    their target here and nowhere else.
    """

    return _delivered_outbound_message_id(
        state,
        endpoint_id=envelope.endpoint_id,
        provider_reply=envelope.provider_reply_to_message_id,
    )


def _delivered_outbound_message_id(
    state: ContextState,
    *,
    endpoint_id: EndpointId,
    provider_reply: str | None,
) -> MessageId | None:
    """Map one provider receipt onto the canonical outbound Message this Job sent."""

    if provider_reply is None:
        return None
    matches = tuple(
        record
        for record in state.delivery.deliveries
        if record.endpoint_id == endpoint_id
        and record.phase is DeliveryPhase.SUCCEEDED
        and record.provider_receipt is not None
        and record.provider_receipt.receipt_id == provider_reply
    )
    if len(matches) > 1:
        raise RuntimeError(
            "CommunicationIngressService provider reply parent is ambiguous; "
            f"endpoint_id={endpoint_id!r} "
            f"receipt_id={provider_reply!r}"
        )
    if not matches:
        return None
    return matches[0].message_id


__all__ = [
    "CommunicationIngressRuntime",
    "CommunicationIngressService",
    "NormalizedIngressEnvelope",
    "ingress_rejection_reason",
    "normalize_im_event",
]
