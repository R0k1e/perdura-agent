"""Recovered Gateway ingress identity, interaction re-entry, and connection streams.

Every runtime object below is a port implementation around the real production
services: session discovery runs through the real instance gateway deciders and
reducer, Context commands commit on real Context stores, and connection event streams use the production ingress-queue
machinery. No Gateway application logic is re-implemented here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import anyio
import httpx
import pytest
from helpers.conversation_rows import endpoint_row, post
from helpers.instance_rows import (
    after_commands,
    instance_receipt,
    run_command,
)
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.stored_ingress import (
    StoredIngress,
    agent_posts,
    agent_sent,
    open_ingress,
    routed,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    IMAccountPermissionIdentity,
    IMEvent,
    IMIngressMechanism,
    IMMessageRef,
    IMRole,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    InboundEventRefusalKind,
    InboundEventRefused,
    InboundMessageAttachment,
    IngressQueueConfig,
    QueueBackpressurePolicy,
    gateway_profile_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectInputRequest,
    CollectInputResponse,
    InputAnswer,
    InputField,
    InteractionIntent,
    InteractionRequest,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookIMSource
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_im_event,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.webhook_ingress_saga import CommittedWebhookIngressSaga
from perdura.infra.runtime.gateway.im_adapter_coordinator import IMAdapterRuntime
from perdura.kernel.communication.channel_commands import (
    REMOVE_MEMBER,
    RemoveChannelMember,
)
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    CommunicationTransitionError,
)
from perdura.kernel.communication.channel_rows import CHANNEL_COMMANDS
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS, response_to
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.instance.gateways import (
    RegisterGatewaySession,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.webhooks import (
    WEBHOOK_DELIVERY_RECEIVED,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookDeliveryReceived,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookSecretRef,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.plugins.builtin.telegram.adapter import (
    enrich_telegram_webhook_event,
    parse_telegram_update,
)
from perdura.plugins.builtin.telegram.committed_webhook import (
    TelegramCommittedWebhookIngressPlanner,
)
from perdura.plugins.gateway.common.ingress_queue import IngressQueueFullError
from perdura.plugins.gateway.common.rest_support import EventQueueAdapterMixin
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    ResourceId,
    RuntimeComponentId,
    SecretBindingId,
)
from pydantic import BaseModel, TypeAdapter

_PLATFORM = "telegram"
_CONNECTION = "main"
_CHAT = "chat-1"
_CHANNEL = ChannelId("channel-1")
_CONTEXT = ContextId("context-1")
_OTHER_CONTEXT = ContextId("context-2")
_INTERACTION_REQUEST = TypeAdapter(InteractionRequest)


def _profile(connection: str = _CONNECTION) -> GatewayProfile:
    owner = IMProfileOwner.instance()
    return GatewayProfile(
        profile_id=gateway_profile_id(owner, _PLATFORM, connection),
        platform=_PLATFORM,
        connection_name=connection,
        owner=owner,
    )


def _session_endpoint(connection: str = _CONNECTION, chat: str = _CHAT) -> EndpointId:
    return im_session_endpoint_id(_PLATFORM, connection, chat)


def _verified_account(
    connection: str = _CONNECTION,
) -> MessagingAccountPermissionObject:
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform=_PLATFORM,
        profile_name=connection,
        account_identity="fixture-bot",
        service_identity="fixture-service",
    )


def _verified_identity() -> IMAccountPermissionIdentity:
    return IMAccountPermissionIdentity(
        principal="fixture-bot", service="fixture-service"
    )


def _text_event(
    *,
    text: str = "hello",
    message_id: str = "provider-message-1",
    event_id: str = "",
    chat: str = _CHAT,
) -> IMEvent:
    return IMEvent(
        chat_id=chat,
        sender_id="user-1",
        sender_name="User",
        text=text,
        message_id=message_id,
        event_id=event_id,
        source_account_identity=_verified_identity(),
        raw={},
    )


def _runtime_message(
    message_id: str,
    name: MessageName,
    payload: BaseModel,
    at: float,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("recovered-gateway-lifecycle"),
            ),
            at=OccurredAt(at),
        ),
        data=payload,
    )


def _chat_endpoint(
    endpoint_id: EndpointId,
    *,
    context_id: ContextId = _CONTEXT,
    account: MessagingAccountPermissionObject | None = None,
) -> CommunicationEndpoint:
    platform, connection, session = str(endpoint_id).split(":")[1:4]
    return CommunicationEndpoint(
        endpoint_id=endpoint_id,
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=platform,
            connection=connection,
            session=session,
            name="Session",
            owner_context_id=context_id,
            profile_id=gateway_profile_id(
                IMProfileOwner.instance(), platform, connection
            ),
            profile_owner=IMProfileOwner.instance(),
            setup_account=account or _verified_account(connection),
        ),
    )


def _bound_rows(
    *endpoint_ids: EndpointId,
    context_id: ContextId = _CONTEXT,
    channel_id: ChannelId = _CHANNEL,
    account: MessagingAccountPermissionObject | None = None,
) -> tuple[BaseModel, ...]:
    """The Agent in its Channel with these provider conversations."""

    return routed(
        context_id,
        channel_id,
        *(
            _chat_endpoint(item, context_id=context_id, account=account)
            for item in endpoint_ids
        ),
    )


class _RecordedResources(ResourceApplicationService):
    """Keeps what the Context's Resource authority was asked to register."""

    def __init__(
        self,
        owner: ResourceApplicationService,
        registered: list[tuple[IdempotencyKey, bytes, MediaType, ResourceId]],
    ) -> None:
        self._owner, self._recorded = owner, registered

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        resource_id = await self._owner.register(
            idempotency_key=idempotency_key,
            data=data,
            media_type=media_type,
            occurred_at=occurred_at,
        )
        self._recorded.append((idempotency_key, data, media_type, resource_id))
        return resource_id


class _GatewayRuntime(StoredIngress):
    """Stored Contexts that also say in which order the Host was written to."""

    def __init__(self, state, contexts) -> None:
        super().__init__(state, contexts)
        self.effects: list[str] = []
        self.registered: list[tuple[IdempotencyKey, bytes, MediaType, ResourceId]] = []
        self.expected_posts = 0
        self.posts_reached: anyio.Event | None = None

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        return _RecordedResources(
            super().context_resource_service(context_id), self.registered
        )

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.state, facts = run_command(self.state, command.data)
        assert isinstance(command.data, RegisterGatewaySession)
        self.effects.append(f"session-registered:{command.data.session.session_id}")
        return instance_receipt(self.state, facts)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        receipt = await super().submit(context_id, command, deadline=deadline)
        data = command.data
        self.effects.append(
            "message-posted:"
            + str(
                data.response_message_id
                if command.name == RESOLVE_INTERACTION
                else data.message_id
            )
        )
        if (
            self.posts_reached is not None
            and len(self.submitted) >= self.expected_posts
        ):
            self.posts_reached.set()
        return receipt


_OPENED: list[_GatewayRuntime] = []


@pytest.fixture(autouse=True)
async def _closes_contexts():
    yield
    while _OPENED:
        await _OPENED.pop().aclose()


async def _runtime(
    folder: Path, contexts: dict[ContextId, tuple[BaseModel, ...]]
) -> _GatewayRuntime:
    runtime = cast(
        _GatewayRuntime,
        await open_ingress(folder, _profile(), contexts, runtime=_GatewayRuntime),
    )
    _OPENED.append(runtime)
    return runtime


async def _bound_runtime(folder: Path) -> _GatewayRuntime:
    return await _runtime(folder, {_CONTEXT: _bound_rows(_session_endpoint())})


async def _messages(
    runtime: _GatewayRuntime, context_id: ContextId = _CONTEXT
) -> tuple[PostedCommunicationMessage, ...]:
    return await runtime.read(context_id, lambda rows: rows.all(MESSAGE))


async def _answer_to(
    runtime: _GatewayRuntime, request_id: str
) -> PostedCommunicationMessage | None:
    return await runtime.read(
        _CONTEXT, lambda rows: response_to(rows, MessageId(request_id))
    )


async def _posted(
    runtime: _GatewayRuntime, index: int
) -> PostCommunicationMessage | PostedCommunicationMessage:
    context_id, command = runtime.submitted[index]
    if isinstance(command.data, ResolveInteraction):
        response_id = str(command.data.response_message_id)
        response = await runtime.read(
            context_id, lambda rows: rows.get(MESSAGE, response_id)
        )
        assert response is not None
        return response
    return PostCommunicationMessage.model_validate(command.data)


# --- GATEWAY-SALVAGE-001: canonical ingress identity and routing ---------


@pytest.mark.anyio
async def test_ingress_discovers_the_session_before_committing_one_routed_post(
    tmp_path: Path,
) -> None:
    runtime = await _bound_runtime(tmp_path)

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_profile(), _text_event())

    endpoint_id = _session_endpoint()
    assert runtime.effects == [
        f"session-registered:{endpoint_id}",
        f"message-posted:{(await _posted(runtime, 0)).message_id}",
    ]
    assert tuple(session.session_id for session in runtime.state.gateways.sessions) == (
        str(endpoint_id),
    )
    assert len(runtime.submitted) == 1
    assert runtime.submitted[0][0] == _CONTEXT
    assert (await _posted(runtime, 0)).channel_id == _CHANNEL
    assert (await _posted(runtime, 0)).sender_endpoint_id == endpoint_id


@pytest.mark.anyio
async def test_provider_identity_is_preserved_without_becoming_the_message_id(
    tmp_path: Path,
) -> None:
    runtime = await _bound_runtime(tmp_path)
    endpoint_id = _session_endpoint()
    parent = MessageId("canonical-parent-1")
    await agent_posts(runtime, _CONTEXT, _CHANNEL, str(parent))
    await agent_sent(runtime, _CONTEXT, endpoint_id, "provider-99", parent)
    event = _text_event(
        message_id="provider-7", event_id="provider-event-8"
    ).model_copy(
        update={
            "reply_to_message_id": "provider-99",
            "attachments": (
                InboundMessageAttachment(
                    name="photo.jpg",
                    content_type=MediaType("image/jpeg"),
                    content=b"image-bytes",
                ),
            ),
        }
    )

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_profile(), event)

    posted = await _posted(runtime, 0)
    assert str(posted.message_id) not in {
        event.message_id,
        event.event_id,
        event.reply_to_message_id,
    }
    assert posted.reply_to == parent
    assert posted.attachments[0].name == "photo.jpg"
    (registration,) = runtime.registered
    assert posted.attachments[0].resource_id == registration[3]
    envelope = normalize_im_event(_profile(), event, occurred_at=OccurredAt(10.0))
    assert envelope.provider_reply_to_message_id == "provider-99"
    assert envelope.endpoint_id == endpoint_id
    other_event = event.model_copy(update={"event_id": "provider-event-9"})
    assert (
        normalize_im_event(
            _profile(), other_event, occurred_at=OccurredAt(10.0)
        ).idempotency_key
        != envelope.idempotency_key
    )


@pytest.mark.anyio
async def test_redelivered_event_is_idempotent_and_distinct_events_keep_order(
    tmp_path: Path,
) -> None:
    runtime = await _bound_runtime(tmp_path)
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    first = _text_event(text="one", message_id="provider-1")
    second = _text_event(text="two", message_id="provider-2")

    await service.ingest_provider_event(_profile(), first)
    await service.ingest_provider_event(_profile(), first)
    await service.ingest_provider_event(_profile(), second)

    assert len(runtime.submitted) == 2
    assert runtime.submitted[1][1].command_id != runtime.submitted[0][1].command_id
    assert (await _posted(runtime, 1)).message_id != (
        await _posted(runtime, 0)
    ).message_id
    texts = tuple(
        item.content.text
        for item in await _messages(runtime)
        if isinstance(item.content, TextMessageContent)
    )
    assert texts == ("one", "two")


@pytest.mark.anyio
async def test_telegram_chats_keep_distinct_messages_with_equal_provider_numbers(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(
        tmp_path,
        {
            _CONTEXT: _bound_rows(
                _session_endpoint(chat="100"), _session_endpoint(chat="200")
            )
        },
    )
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    for chat, text in ((100, "first chat"), (200, "second chat")):
        event = parse_telegram_update(
            {
                "update_id": 50,
                "message": {
                    "message_id": 10,
                    "chat": {"id": chat, "type": "private"},
                    "from": {"id": 9, "first_name": "User"},
                    "text": text,
                },
            }
        )
        assert event is not None
        event = event.model_copy(
            update={"source_account_identity": _verified_identity()}
        )
        await service.ingest_provider_event(_profile(), event)
    texts = tuple(
        message.content.text
        for message in await _messages(runtime)
        if isinstance(message.content, TextMessageContent)
    )
    assert texts == ("first chat", "second chat")


@pytest.mark.anyio
async def test_telegram_utf16_mention_after_emoji_addresses_the_context(
    tmp_path: Path,
) -> None:
    runtime = await _bound_runtime(tmp_path)
    event = parse_telegram_update(
        {
            "update_id": 51,
            "message": {
                "message_id": 11,
                "chat": {"id": _CHAT, "type": "supergroup"},
                "from": {"id": 9, "first_name": "User"},
                "text": "😀😀 @bot",
                "entities": [{"type": "mention", "offset": 5, "length": 4}],
            },
        },
        agent_identity="bot",
    )
    assert event is not None
    event = event.model_copy(update={"source_account_identity": _verified_identity()})
    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_profile(), event)
    assert (await _posted(runtime, 0)).addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_committed_telegram_webhook_keeps_supported_media_before_posting(
    tmp_path: Path,
) -> None:
    fail_download = True
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="telegram",
        profile_name="main",
        account_identity="fixture-bot",
        service_identity="fixture-service",
    )
    binding = SecretBindingMetadata(
        name="fixture-webhook-secret",
        binding_identity=SecretBindingId("fixture-webhook-binding"),
        owner=account.owner,
    )

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getFile"):
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "report.txt"}}
            )
        if fail_download:
            raise httpx.ConnectError("attachment unavailable", request=request)
        return httpx.Response(200, content=b"complete report")

    async def enrich(profile: GatewayProfile, event: IMEvent) -> IMEvent:
        assert profile == _profile()
        return await enrich_telegram_webhook_event(
            event,
            token="test-token",
            egress=configured_transport_egress(httpx.MockTransport(provider)),
        )

    runtime = await _runtime(
        tmp_path,
        {_CONTEXT: _bound_rows(_session_endpoint(chat="100"), account=account)},
    )
    endpoint = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("im-telegram-main"),
        auth_kind=WebhookAuthKind.HMAC_SHA256,
        credential_ref=WebhookSecretRef("fixture-webhook-secret"),
        credential_binding=binding,
        im_account=account,
        provider="telegram",
        profile_id=_profile().profile_id,
        public_base_url="https://perdura.example",
        enabled_mechanisms=frozenset({IMIngressMechanism.WEBHOOK}),
    )
    runtime.state = after_commands(
        runtime.state,
        RegisterWebhookEndpoint(
            config=endpoint,
            message_id=MessageId("webhook-endpoint"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    committed = _runtime_message(
        "media-webhook",
        WEBHOOK_DELIVERY_RECEIVED,
        WebhookDeliveryReceived(
            endpoint_id=endpoint.endpoint_id,
            delivery_id=None,
            event_name="telegram.webhook",
            im_source=WebhookIMSource(
                profile=_profile(), account=account, credential_binding=binding
            ),
            payload={
                "update_id": 70,
                "message": {
                    "message_id": 12,
                    "chat": {"id": 100, "type": "private"},
                    "from": {"id": 9, "first_name": "User"},
                    "document": {"file_id": "file-1", "file_name": "report.txt"},
                },
            },
            headers=(),
        ),
        2.0,
    )
    saga = CommittedWebhookIngressSaga(
        TelegramCommittedWebhookIngressPlanner(),
        enrich=enrich,
        approval_grants=HostApprovalGrants(),
    )
    with pytest.raises(httpx.ConnectError):
        await saga.execute(runtime, committed)
    assert runtime.registered == []
    assert runtime.submitted == []
    fail_download = False
    await saga.execute(runtime, committed)
    assert tuple(content for _, content, _, _ in runtime.registered) == (
        b"complete report",
    )
    assert (await _posted(runtime, 0)).attachments[0].name == "report.txt"


@pytest.mark.anyio
async def test_unbound_and_ambiguous_ingress_is_discoverable_but_not_delivered(
    tmp_path: Path,
) -> None:
    approval_grants = HostApprovalGrants()
    ownerless = await _runtime(tmp_path / "ownerless", {})

    result = await CommunicationIngressService(
        ownerless, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(
        normalize_im_event(_profile(), _text_event(), occurred_at=OccurredAt(10.0))
    )
    assert result.route_count == 0

    assert ownerless.submitted == []
    assert tuple(
        session.session_id for session in ownerless.state.gateways.sessions
    ) == (str(_session_endpoint()),)

    ambiguous = await _runtime(
        tmp_path / "ambiguous",
        {
            _CONTEXT: _bound_rows(_session_endpoint()),
            _OTHER_CONTEXT: routed(
                _OTHER_CONTEXT,
                ChannelId("channel-2"),
                _chat_endpoint(_session_endpoint(), context_id=_OTHER_CONTEXT),
            ),
        },
    )
    with pytest.raises(RuntimeError, match="ambiguous"):
        await CommunicationIngressService(
            ambiguous, approval_grants=approval_grants, always_allow=None
        ).ingest_provider_event(_profile(), _text_event())
    assert ambiguous.submitted == []

    result = await CommunicationIngressService(
        ambiguous, approval_grants=approval_grants, always_allow=None
    ).ingest(
        normalize_im_event(_profile(), _text_event(), occurred_at=OccurredAt(10.0))
    )
    assert result.route_count == 2
    assert result.submitted_effect_count == 0
    assert result.endpoint_id == _session_endpoint()


@pytest.mark.anyio
async def test_self_control_and_disallowed_ingress_is_dropped_with_a_reason(
    tmp_path: Path,
) -> None:
    runtime = await _bound_runtime(tmp_path)
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    self_authored = _text_event(text="agent echo", message_id="self-1").model_copy(
        update={"role": _agent_role()}
    )
    control_command = _text_event(text="/stop", message_id="control-1")

    await service.ingest_provider_event(_profile(), self_authored)
    await service.ingest_provider_event(_profile(), control_command)

    assert runtime.submitted == []


def _agent_role() -> object:
    return IMRole.AGENT


@pytest.mark.anyio
async def test_rebound_membership_sends_future_ingress_only_to_the_new_owner(
    tmp_path: Path,
) -> None:
    endpoint_id = _session_endpoint()
    runtime = await _runtime(
        tmp_path,
        {
            _CONTEXT: _bound_rows(endpoint_id),
            _OTHER_CONTEXT: _bound_rows(
                context_id=_OTHER_CONTEXT, channel_id=ChannelId("channel-2")
            ),
        },
    )
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )

    await service.ingest_provider_event(_profile(), _text_event(message_id="first"))
    assert [context_id for context_id, _ in runtime.submitted] == [_CONTEXT]

    await runtime.contexts[_CONTEXT].store.run(
        CHANNEL_COMMANDS,
        REMOVE_MEMBER,
        RemoveChannelMember(
            channel_id=_CHANNEL,
            endpoint_id=endpoint_id,
            message_id=MessageId("rebind-remove"),
            occurred_at=OccurredAt(9.0),
        ),
        command_id="rebind-remove",
    )
    await runtime.contexts[_OTHER_CONTEXT].store.step(
        lambda tx: tx.put(
            endpoint_row(_chat_endpoint(endpoint_id, context_id=_OTHER_CONTEXT)),
            ChannelMembership(
                channel_id=ChannelId("channel-2"), endpoint_id=endpoint_id
            ),
        )
    )

    await service.ingest_provider_event(_profile(), _text_event(message_id="second"))

    assert [context_id for context_id, _ in runtime.submitted] == [
        _CONTEXT,
        _OTHER_CONTEXT,
    ]
    assert (await _posted(runtime, 1)).channel_id == ChannelId("channel-2")


class _TypingAdapter(EventQueueAdapterMixin):
    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return _verified_identity()

    """Typing-capable IM connection port built on the production queue mixin."""

    def __init__(self) -> None:
        self.init_event_queue(
            queue_config=IngressQueueConfig(
                maxsize=8, backpressure_policy=QueueBackpressurePolicy.BLOCK
            )
        )
        self.typing_chats: list[str] = []

    def begin_typing(self, chat_id: str) -> None:
        self.typing_chats.append(chat_id)

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        await self.close_event_queue()

    def events(self) -> AsyncIterator[IMEvent]:
        return self.iter_queued_events()

    async def offer(self, event: IMEvent) -> None:
        await self.queue_event(event)

    async def send(self, request: IMSendRequest) -> IMSendResult:
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(chat_id=request.chat_id, message_id="sent-1"),
            raw={},
        )


@dataclass(frozen=True)
class _FixedAdapterBuilder:
    adapters: dict[GatewayProfileId, _TypingAdapter]

    def build(self, profile: GatewayProfile) -> _TypingAdapter:
        return self.adapters[profile.profile_id]


@pytest.mark.anyio
async def test_typing_starts_only_after_accepted_delivery(tmp_path: Path) -> None:
    runtime = await _bound_runtime(tmp_path)
    runtime.expected_posts = 1
    runtime.posts_reached = anyio.Event()
    adapter = _TypingAdapter()
    async with IMAdapterRuntime(
        builder=_FixedAdapterBuilder({_profile().profile_id: adapter}),
        ingress=CommunicationIngressService(
            runtime, approval_grants=HostApprovalGrants(), always_allow=None
        ),
    ) as transport:
        await transport.connect(_profile())
        await adapter.offer(_text_event())
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await runtime.posts_reached.wait()
        await transport.disconnect(platform=_PLATFORM, name=_CONNECTION)

    assert len(runtime.submitted) == 1
    assert adapter.typing_chats == [_CHAT]


# --- GATEWAY-SALVAGE-006: interaction postback and pending state ---------


async def _asking_runtime(
    folder: Path, **requests: InteractionRequest
) -> _GatewayRuntime:
    """The bound Context after it asked these, each in a card of its own."""

    runtime = await _bound_runtime(folder)
    for name, request in requests.items():
        await runtime.contexts[_CONTEXT].store.run(
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post(
                name.replace("_", "-"),
                sender=context_endpoint_id(_CONTEXT),
                channel_id=_CHANNEL,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=_CONTEXT,
                    run_id=None,
                    request=request,
                ),
            ),
            command_id=name,
        )
    return runtime


def _approval_request() -> ApprovalRequest:
    return ApprovalRequest(
        goal_epoch=0,
        intent=InteractionIntent.APPROVAL,
        title="Update Context",
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=ContextPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID, context_id=_CONTEXT
                        ),
                        level=PermissionLevel.READ_WRITE,
                    ),
                ),
                reason="Update the selected Context",
            ),
        ),
    )


def _collect_input_request() -> CollectInputRequest:
    return CollectInputRequest(
        intent=InteractionIntent.COLLECT_INPUT,
        title="Details",
        body="Fill in",
        fields=(InputField(key="ticket", label="Ticket"),),
    )


def _approve() -> dict[str, object]:
    return ApprovalResponse(
        intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
    ).model_dump(mode="json")


def _postback_event(*, request_id: str, response: object, message_id: str) -> IMEvent:
    return _text_event(text="", message_id=message_id).model_copy(
        update={
            "raw": {
                "interaction_kind": "interaction_response",
                "request_message_id": request_id,
                "response": response,
            }
        }
    )


@pytest.mark.anyio
async def test_form_and_approval_responses_preserve_request_identity_and_fields(
    tmp_path: Path,
) -> None:
    runtime = await _asking_runtime(
        tmp_path,
        approval_request=_INTERACTION_REQUEST.validate_python(_approval_request()),
        form_request=_INTERACTION_REQUEST.validate_python(_collect_input_request()),
    )
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )

    await service.ingest_provider_event(
        _profile(),
        _postback_event(
            request_id="approval-request",
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.APPROVE,
                comment="ship it",
            ).model_dump(mode="json"),
            message_id="callback-1",
        ),
    )
    await service.ingest_provider_event(
        _profile(),
        _postback_event(
            request_id="form-request",
            response=CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="ticket", value="OPS-42"),),
            ).model_dump(mode="json"),
            message_id="callback-2",
        ),
    )

    approval_reply = await _posted(runtime, 0)
    form_reply = await _posted(runtime, 1)
    assert approval_reply.reply_to == MessageId("approval-request")
    assert form_reply.reply_to == MessageId("form-request")
    assert isinstance(approval_reply.content, InteractionResponseContent)
    assert isinstance(form_reply.content, InteractionResponseContent)
    approval_response = approval_reply.content.response
    form_response = form_reply.content.response
    assert isinstance(approval_response, ApprovalResponse)
    assert isinstance(form_response, CollectInputResponse)
    assert approval_response.decision is ApprovalDecision.APPROVE
    assert approval_response.comment == "ship it"
    assert form_response.answers[0].field_key == "ticket"
    assert form_response.answers[0].value == "OPS-42"


@pytest.mark.anyio
async def test_provider_callback_resolves_only_an_explicit_request_reference(
    tmp_path: Path,
) -> None:
    runtime = await _asking_runtime(
        tmp_path,
        approval_request=_INTERACTION_REQUEST.validate_python(_approval_request()),
    )
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )

    for raw in (
        {"interaction_kind": "interaction_response", "response": _approve()},
        {
            "interaction_kind": "interaction_response",
            "request_message_id": "   ",
            "response": _approve(),
        },
        {
            "interaction_kind": "interaction_response",
            "request_message_id": "approval-request",
            "response": "approve",
        },
    ):
        event = _text_event(text="", message_id="callback").model_copy(
            update={"raw": raw}
        )
        with pytest.raises(ValueError, match="request_message_id"):
            await service.ingest_provider_event(_profile(), event)

    assert runtime.submitted == []

    await service.ingest_provider_event(
        _profile(),
        _postback_event(
            request_id="approval-request",
            response=_approve(),
            message_id="callback-ok",
        ),
    )
    assert (await _posted(runtime, 0)).reply_to == MessageId("approval-request")


@pytest.mark.anyio
async def test_mismatched_missing_and_resolved_responses_are_refused(
    tmp_path: Path,
) -> None:
    runtime = await _asking_runtime(
        tmp_path,
        approval_request=_INTERACTION_REQUEST.validate_python(_approval_request()),
    )
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )

    with pytest.raises(InboundEventRefused) as mismatched:
        await service.ingest_provider_event(
            _profile(),
            _postback_event(
                request_id="approval-request",
                response=CollectInputResponse(
                    intent=InteractionIntent.COLLECT_INPUT,
                    answers=(InputAnswer(field_key="ticket", value="OPS-1"),),
                ).model_dump(mode="json"),
                message_id="mismatch",
            ),
        )

    with pytest.raises(InboundEventRefused) as missing:
        await service.ingest_provider_event(
            _profile(),
            _postback_event(
                request_id="unknown-request",
                response=_approve(),
                message_id="missing",
            ),
        )

    await service.ingest_provider_event(
        _profile(),
        _postback_event(
            request_id="approval-request",
            response=_approve(),
            message_id="callback-1",
        ),
    )
    assert await _answer_to(runtime, "approval-request") is not None

    with pytest.raises(InboundEventRefused) as resolved:
        await service.ingest_provider_event(
            _profile(),
            _postback_event(
                request_id="approval-request",
                response=_approve(),
                message_id="callback-2",
            ),
        )
    assert len(runtime.submitted) == 1
    assert [refused.value.kind for refused in (mismatched, missing, resolved)] == [
        InboundEventRefusalKind.CONTEXT_REFUSED,
        InboundEventRefusalKind.UNKNOWN_REQUEST,
        InboundEventRefusalKind.CONTEXT_REFUSED,
    ]
    assert isinstance(mismatched.value.__cause__, CommunicationTransitionError)


@pytest.mark.anyio
async def test_unreferenced_plain_text_remains_ordinary_inbound_content(
    tmp_path: Path,
) -> None:
    runtime = await _asking_runtime(
        tmp_path,
        approval_request=_INTERACTION_REQUEST.validate_python(_approval_request()),
    )

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(
        _profile(), _text_event(text="just chatting", message_id="plain-1")
    )

    posted = await _posted(runtime, 0)
    assert isinstance(posted.content, TextMessageContent)
    assert posted.content.text == "just chatting"
    assert posted.reply_to is None
    assert await _answer_to(runtime, "approval-request") is None


# --- GATEWAY-SALVAGE-011: isolated connection event stream ---------------


class _StreamAdapter(EventQueueAdapterMixin):
    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return _verified_identity()

    """Bounded connection port built on the production ingress-queue machinery."""

    def __init__(self, *, maxsize: int, policy: QueueBackpressurePolicy) -> None:
        self.init_event_queue(
            queue_config=IngressQueueConfig(maxsize=maxsize, backpressure_policy=policy)
        )
        self.disconnect_count = 0

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.disconnect_count += 1
        await self.close_event_queue()

    def events(self) -> AsyncIterator[IMEvent]:
        return self.iter_queued_events()

    async def offer(self, event: IMEvent) -> None:
        await self.queue_event(event)

    async def send(self, request: IMSendRequest) -> IMSendResult:
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(chat_id=request.chat_id, message_id="sent-1"),
            raw={},
        )


@pytest.mark.anyio
async def test_connection_event_streams_preserve_source_order() -> None:
    adapter = _StreamAdapter(maxsize=16, policy=QueueBackpressurePolicy.BLOCK)
    texts = tuple(f"event-{index}" for index in range(12))
    for text in texts:
        await adapter.offer(_text_event(text=text, message_id=text))
    await adapter.disconnect()

    observed = [event.text async for event in adapter.events()]

    assert tuple(observed) == texts


@pytest.mark.anyio
async def test_two_connections_do_not_block_or_reorder_one_another() -> None:
    slow = _StreamAdapter(maxsize=4, policy=QueueBackpressurePolicy.BLOCK)
    fast = _StreamAdapter(maxsize=8, policy=QueueBackpressurePolicy.BLOCK)
    for index in range(2):
        await slow.offer(_text_event(text=f"slow-{index}", message_id=f"s{index}"))
    for index in range(4):
        await fast.offer(_text_event(text=f"fast-{index}", message_id=f"f{index}"))

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await fast.disconnect()
        observed = [event.text async for event in fast.events()]

    assert observed == ["fast-0", "fast-1", "fast-2", "fast-3"]
    assert slow.disconnect_count == 0
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await slow.disconnect()
        assert [event.text async for event in slow.events()] == ["slow-0", "slow-1"]


@pytest.mark.anyio
async def test_disconnect_drains_buffered_events_and_closes_once() -> None:
    adapter = _StreamAdapter(maxsize=8, policy=QueueBackpressurePolicy.SHED_WITH_ERROR)
    await adapter.offer(_text_event(text="kept-0", message_id="k0"))
    await adapter.offer(_text_event(text="kept-1", message_id="k1"))

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await adapter.disconnect()
        drained = [event.text async for event in adapter.events()]

    assert drained == ["kept-0", "kept-1"]
    assert adapter.disconnect_count == 1


@pytest.mark.anyio
async def test_disconnect_is_finite_and_tolerates_a_full_bounded_queue() -> None:
    adapter = _StreamAdapter(maxsize=2, policy=QueueBackpressurePolicy.SHED_WITH_ERROR)
    await adapter.offer(_text_event(text="kept-0", message_id="k0"))
    await adapter.offer(_text_event(text="kept-1", message_id="k1"))
    with pytest.raises(IngressQueueFullError) as shed:
        await adapter.offer(_text_event(text="shed", message_id="k2"))
    assert shed.value.maxsize == 2

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await adapter.disconnect()
        drained = [event.text async for event in adapter.events()]

    assert drained == ["kept-0", "kept-1"]
    assert adapter.disconnect_count == 1


@pytest.mark.anyio
async def test_host_consumes_connections_only_through_the_public_adapter_port(
    tmp_path: Path,
) -> None:
    runtime = await _bound_runtime(tmp_path)
    runtime.expected_posts = 2
    runtime.posts_reached = anyio.Event()
    adapter = _StreamAdapter(maxsize=8, policy=QueueBackpressurePolicy.BLOCK)
    await adapter.offer(_text_event(text="one", message_id="p1"))
    await adapter.offer(_text_event(text="two", message_id="p2"))

    async with IMAdapterRuntime(
        builder=_FixedAdapterBuilder({_profile().profile_id: adapter}),
        ingress=CommunicationIngressService(
            runtime, approval_grants=HostApprovalGrants(), always_allow=None
        ),
    ) as transport:
        await transport.connect(_profile())
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await runtime.posts_reached.wait()
        await transport.disconnect(platform=_PLATFORM, name=_CONNECTION)

    texts = tuple(
        item.content.text
        for item in await _messages(runtime)
        if isinstance(item.content, TextMessageContent)
    )
    assert texts == ("one", "two")
    assert adapter.disconnect_count == 1


pytestmark = pytest.mark.contract_family("runtime.gateway")
