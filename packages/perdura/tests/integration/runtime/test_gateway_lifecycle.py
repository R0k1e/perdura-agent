"""Recovered Gateway ingress identity, interaction re-entry, and connection streams.

Every runtime object below is a port implementation around the real production
services: session discovery runs through the real instance gateway deciders and
reducer, Context commands are decided and reduced by the real communication
authority, and connection event streams use the production ingress-queue
machinery. No Gateway application logic is re-implemented here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import anyio
import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_message_registry
from helpers.context_execution import read_responsible
from helpers.instance_state import build_empty_instance_settings
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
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
from perdura.abi.tool.availability import AgentRole
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_im_event,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.webhook_ingress_saga import CommittedWebhookIngressSaga
from perdura.infra.runtime.gateway.im_adapter_coordinator import IMAdapterRuntime
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.attention_queries import pending_attention
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
    decide_resolve_interaction,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    DELIVERY_REQUESTED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    MEMBER_REMOVED,
    ChannelCreated,
    DeliveryRequested,
    DeliveryTargetKind,
    EndpointRegistered,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    MemberAdded,
    MemberRemoved,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.policy import plan_provider_deliveries
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.communication.reducer import (
    CommunicationState,
    CommunicationTransitionError,
    reduce_communication,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import (
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
    ProviderReceipt,
)
from perdura.kernel.delivery.reducer import reduce_delivery_requested
from perdura.kernel.instance.gateways import (
    InstanceGatewayState,
    RegisterGatewaySession,
    decide_register_gateway_session,
    reduce_gateway_message,
)
from perdura.kernel.instance.webhooks import (
    WEBHOOK_DELIVERY_RECEIVED,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookDeliveryReceived,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookSecretRef,
    decide_register_webhook_endpoint,
    reduce_webhook_message,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.models import RunInvocation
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
    DeliveryId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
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
_RUN = RunId("run-1")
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


def _with_context_owned_channel(
    state: CommunicationState,
    *,
    context_id: ContextId = _CONTEXT,
    channel_id: ChannelId,
    at: float,
) -> CommunicationState:
    context_endpoint = context_endpoint_id(context_id)
    if not any(
        item.endpoint.endpoint_id == context_endpoint for item in state.endpoints
    ):
        state = reduce_communication(
            state,
            _runtime_message(
                "setup-context-endpoint",
                ENDPOINT_REGISTERED,
                EndpointRegistered(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=context_endpoint,
                        descriptor=ContextEndpointDescriptor(
                            kind=EndpointKind.CONTEXT,
                            context_id=context_id,
                            display_name="Agent",
                            role="assistant",
                            driver=LlmDriverSpec(description="gateway test"),
                        ),
                    )
                ),
                at,
            ),
        )
    state = reduce_communication(
        state,
        _runtime_message(
            f"setup-channel-{channel_id}",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=channel_id,
                    name=ChannelName("Agent UI"),
                )
            ),
            at + 0.01,
        ),
    )
    return reduce_communication(
        state,
        _runtime_message(
            f"setup-context-member-{channel_id}",
            MEMBER_ADDED,
            MemberAdded(channel_id=channel_id, endpoint_id=context_endpoint),
            at + 0.02,
        ),
    )


def _with_im_member(
    state: CommunicationState,
    *,
    context_id: ContextId = _CONTEXT,
    endpoint_id: EndpointId,
    channel_id: ChannelId,
    at: float,
    account: MessagingAccountPermissionObject | None = None,
) -> CommunicationState:
    if not any(item.endpoint.endpoint_id == endpoint_id for item in state.endpoints):
        platform, connection, session = str(endpoint_id).split(":")[1:4]
        state = reduce_communication(
            state,
            _runtime_message(
                f"setup-im-endpoint-{endpoint_id}",
                ENDPOINT_REGISTERED,
                EndpointRegistered(
                    endpoint=CommunicationEndpoint(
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
                ),
                at,
            ),
        )
    return reduce_communication(
        state,
        _runtime_message(
            f"setup-im-member-{channel_id}-{endpoint_id}",
            MEMBER_ADDED,
            MemberAdded(channel_id=channel_id, endpoint_id=endpoint_id),
            at + 0.01,
        ),
    )


def _bound_communication(
    *,
    context_id: ContextId = _CONTEXT,
    endpoint_id: EndpointId | None = None,
    channel_id: ChannelId = _CHANNEL,
    account: MessagingAccountPermissionObject | None = None,
) -> CommunicationState:
    state = _with_context_owned_channel(
        CommunicationState(),
        context_id=context_id,
        channel_id=channel_id,
        at=0.1,
    )
    if endpoint_id is None:
        return state
    return _with_im_member(
        state,
        context_id=context_id,
        endpoint_id=endpoint_id,
        channel_id=channel_id,
        at=0.4,
        account=account,
    )


class _ResourceService(ResourceApplicationService):
    """Deterministic same-Context Resource authority for inbound attachment bytes."""

    def __init__(self) -> None:
        self.registered: list[tuple[IdempotencyKey, bytes, MediaType]] = []

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        del occurred_at
        self.registered.append((idempotency_key, data, media_type))
        return ResourceId(f"resource-{len(self.registered)}")


def _receipt(message_id: str) -> AppendReceipt:
    return AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId(message_id),),
    )


@dataclass
class _GatewayRuntime:
    """CommunicationIngressRuntime backed by Instance and Context owner ports."""

    contexts: dict[ContextId, ContextState]
    instance_state: InstanceState = field(
        default_factory=lambda: InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_profile(),)),
        )
    )
    effects: list[str] = field(default_factory=list)
    context_commands: list[tuple[ContextId, Command]] = field(default_factory=list)
    resources: _ResourceService = field(default_factory=_ResourceService)
    expected_posts: int = 0
    posts_reached: anyio.Event | None = None

    @property
    def state(self) -> InstanceState:
        return self.instance_state

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self.contexts)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.contexts[context_id]

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        if context_id not in self.contexts:
            raise AssertionError(
                f"unknown Context resource owner; context_id={context_id!r}"
            )
        return self.resources

    async def read_instance_command_receipt(self, command_id):
        """This routing fixture has no retained discovery source receipts."""
        return None

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        if not isinstance(data, RegisterGatewaySession):
            raise AssertionError(f"unexpected instance command; name={command.name!r}")
        message = decide_register_gateway_session(data, self.instance_state.gateways)
        self.instance_state = self.instance_state.model_copy(
            update={
                "gateways": reduce_gateway_message(
                    self.instance_state.gateways, message
                )
            }
        )
        self.effects.append(f"session-registered:{data.session.session_id}")
        return _receipt(str(message.meta.id))

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        if command.name == RESOLVE_INTERACTION:
            resolution = ResolveInteraction.model_validate(command.data)
            current = self.contexts[context_id]
            definitions = context_message_registry()
            for fact in decide_resolve_interaction(resolution, current):
                reduced = definitions.resolve_current(fact.meta.name).reducer(
                    current, fact
                )
                assert isinstance(reduced, ContextState)
                current = reduced
            self.contexts[context_id] = current
            self.context_commands.append((context_id, command))
            self.effects.append(f"message-posted:{resolution.response_message_id}")
            return _receipt(str(resolution.response_message_id))
        if command.name != POST_MESSAGE:
            raise AssertionError(f"unexpected Context command; name={command.name!r}")
        posted = PostCommunicationMessage.model_validate(command.data)
        current = self.contexts[context_id]
        if any(
            existing.command_id == command.command_id
            for _, existing in self.context_commands
        ):
            # The canonical MessageLog rejects a replayed CommandId without
            # minting a second Message; record the replay and stop there.
            self.context_commands.append((context_id, command))
            self.effects.append(f"message-replayed:{posted.message_id}")
            return _receipt(str(posted.message_id))
        produced = decide_post_message(
            posted,
            current.communication,
            resources=current.resources,
            resource_validator=lambda endpoint_id, resource_ids, resources: None,
            delivery_planner=plan_provider_deliveries,
        )
        communication = current.communication
        delivery = current.delivery
        for message in produced:
            communication = reduce_communication(communication, message)
            if message.meta.name == DELIVERY_REQUESTED:
                delivery = reduce_delivery_requested(
                    delivery, DeliveryRequested.model_validate(message.data)
                )
        self.contexts[context_id] = current.model_copy(
            update={"communication": communication, "delivery": delivery}
        )
        self.context_commands.append((context_id, command))
        self.effects.append(f"message-posted:{posted.message_id}")
        if (
            self.posts_reached is not None
            and len(self.context_commands) >= self.expected_posts
        ):
            self.posts_reached.set()
        return _receipt(str(posted.message_id))


def _context_state(
    context_id: ContextId,
    communication: CommunicationState,
    *,
    delivery: DeliveryState | None = None,
) -> ContextState:
    state = ContextState(
        record=ContextRecord(
            context_id=context_id,
            responsible_endpoint_id=context_endpoint_id(context_id),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Gateway owner",
            instructions="",
            opened_message_id=MessageId(f"{context_id}-opened"),
        ),
        communication=communication,
        delivery=delivery or DeliveryState(),
    )
    lineage = ContextLineage(nodes=(state.record,))
    admitted = admit_run(
        state,
        RunInvocation(
            context_id=context_id,
            run_id=_RUN,
            operation_id=OperationId(f"{context_id}-run"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    # An approval card belongs to a Run that is executing, not one still queued.
    running = run_by_id(admitted, _RUN).model_copy(update={"phase": RunPhase.RUNNING})
    started = admitted.with_execution(running)
    assert isinstance(started, ContextState)
    return started


def _bound_runtime() -> _GatewayRuntime:
    return _GatewayRuntime(
        contexts={
            _CONTEXT: _context_state(
                _CONTEXT,
                _bound_communication(endpoint_id=_session_endpoint()),
            )
        }
    )


def _posted(
    runtime: _GatewayRuntime, index: int
) -> PostCommunicationMessage | PostedCommunicationMessage:
    context_id, command = runtime.context_commands[index]
    if isinstance(command.data, ResolveInteraction):
        response = message_by_id(
            runtime.contexts[context_id].communication, command.data.response_message_id
        )
        assert response is not None
        return response
    return PostCommunicationMessage.model_validate(command.data)


# --- GATEWAY-SALVAGE-001: canonical ingress identity and routing ---------


@pytest.mark.anyio
async def test_ingress_discovers_the_session_before_committing_one_routed_post() -> (
    None
):
    runtime = _bound_runtime()

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_profile(), _text_event())

    endpoint_id = _session_endpoint()
    assert runtime.effects == [
        f"session-registered:{endpoint_id}",
        f"message-posted:{_posted(runtime, 0).message_id}",
    ]
    assert tuple(session.session_id for session in runtime.state.gateways.sessions) == (
        str(endpoint_id),
    )
    assert len(runtime.context_commands) == 1
    assert runtime.context_commands[0][0] == _CONTEXT
    assert _posted(runtime, 0).channel_id == _CHANNEL
    assert _posted(runtime, 0).sender_endpoint_id == endpoint_id


@pytest.mark.anyio
async def test_provider_identity_is_preserved_without_becoming_the_message_id() -> None:
    runtime = _bound_runtime()
    endpoint_id = _session_endpoint()
    parent = MessageId("canonical-parent-1")
    current = runtime.contexts[_CONTEXT]
    with_parent = reduce_communication(
        current.communication,
        _runtime_message(
            str(parent),
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=_CHANNEL,
                sender_endpoint_id=context_endpoint_id(_CONTEXT),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="agent question"
                ),
                attachments=(),
            ),
            2.0,
        ),
    )
    current = current.model_copy(update={"communication": with_parent})
    runtime.contexts[_CONTEXT] = current.model_copy(
        update={
            "delivery": DeliveryState(
                deliveries=(
                    DeliveryRecord(
                        delivery_id=DeliveryId("delivery-1"),
                        message_id=parent,
                        endpoint_id=endpoint_id,
                        provider_target=ImDeliveryTarget(
                            binding=HostControlDeliveryBinding(),
                            kind=DeliveryTargetKind.IM,
                            provider=_PLATFORM,
                            chat_id=_CHAT,
                            profile_id=gateway_profile_id(
                                IMProfileOwner.instance(), _PLATFORM, _CONNECTION
                            ),
                            profile_owner=IMProfileOwner.instance(),
                        ),
                        phase=DeliveryPhase.SUCCEEDED,
                        completed_attempts=1,
                        provider_receipt=ProviderReceipt(receipt_id="provider-99"),
                    ),
                )
            )
        }
    )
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

    posted = _posted(runtime, 0)
    assert str(posted.message_id) not in {
        event.message_id,
        event.event_id,
        event.reply_to_message_id,
    }
    assert posted.reply_to == parent
    assert posted.attachments[0].name == "photo.jpg"
    assert posted.attachments[0].resource_id == ResourceId("resource-1")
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
async def test_redelivered_event_is_idempotent_and_distinct_events_keep_order() -> None:
    runtime = _bound_runtime()
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    first = _text_event(text="one", message_id="provider-1")
    second = _text_event(text="two", message_id="provider-2")

    await service.ingest_provider_event(_profile(), first)
    await service.ingest_provider_event(_profile(), first)
    await service.ingest_provider_event(_profile(), second)

    assert len(runtime.context_commands) == 2
    assert (
        runtime.context_commands[1][1].command_id
        != runtime.context_commands[0][1].command_id
    )
    assert _posted(runtime, 1).message_id != _posted(runtime, 0).message_id
    texts = tuple(
        item.content.text
        for item in runtime.contexts[_CONTEXT].communication.all_messages()
        if isinstance(item.content, TextMessageContent)
    )
    assert texts == ("one", "two")


@pytest.mark.anyio
async def test_telegram_chats_keep_distinct_messages_with_equal_provider_numbers() -> (
    None
):
    communication = _bound_communication(endpoint_id=_session_endpoint(chat="100"))
    communication = _with_im_member(
        communication,
        endpoint_id=_session_endpoint(chat="200"),
        channel_id=_CHANNEL,
        at=0.6,
    )
    runtime = _GatewayRuntime(
        contexts={_CONTEXT: _context_state(_CONTEXT, communication)}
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
        for message in runtime.contexts[_CONTEXT].communication.all_messages()
        if isinstance(message.content, TextMessageContent)
    )
    assert texts == ("first chat", "second chat")


@pytest.mark.anyio
async def test_telegram_utf16_mention_after_emoji_addresses_the_context() -> None:
    runtime = _bound_runtime()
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
    assert _posted(runtime, 0).addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_committed_telegram_webhook_keeps_supported_media_before_posting() -> (
    None
):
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

    runtime = _GatewayRuntime(
        contexts={
            _CONTEXT: _context_state(
                _CONTEXT,
                _bound_communication(
                    endpoint_id=_session_endpoint(chat="100"), account=account
                ),
            )
        }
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
    registered = decide_register_webhook_endpoint(
        RegisterWebhookEndpoint(
            config=endpoint,
            message_id=MessageId("webhook-endpoint"),
            occurred_at=OccurredAt(1.0),
        ),
        runtime.state.webhooks,
    )
    runtime.instance_state = runtime.state.model_copy(
        update={"webhooks": reduce_webhook_message(runtime.state.webhooks, registered)}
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
    assert runtime.resources.registered == []
    assert runtime.context_commands == []
    fail_download = False
    await saga.execute(runtime, committed)
    assert tuple(content for _, content, _ in runtime.resources.registered) == (
        b"complete report",
    )
    assert _posted(runtime, 0).attachments[0].name == "report.txt"


@pytest.mark.anyio
async def test_unbound_and_ambiguous_ingress_is_discoverable_but_not_delivered() -> (
    None
):
    approval_grants = HostApprovalGrants()
    ownerless = _GatewayRuntime(contexts={})

    result = await CommunicationIngressService(
        ownerless, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(
        normalize_im_event(_profile(), _text_event(), occurred_at=OccurredAt(10.0))
    )
    assert result.route_count == 0

    assert ownerless.context_commands == []
    assert tuple(
        session.session_id for session in ownerless.state.gateways.sessions
    ) == (str(_session_endpoint()),)

    ambiguous = _GatewayRuntime(
        contexts={
            _CONTEXT: _context_state(
                _CONTEXT,
                _bound_communication(endpoint_id=_session_endpoint()),
            ),
            _OTHER_CONTEXT: _context_state(
                _OTHER_CONTEXT,
                _bound_communication(
                    context_id=_OTHER_CONTEXT,
                    endpoint_id=_session_endpoint(),
                    channel_id=ChannelId("channel-2"),
                ),
            ),
        }
    )
    with pytest.raises(RuntimeError, match="ambiguous"):
        await CommunicationIngressService(
            ambiguous, approval_grants=approval_grants, always_allow=None
        ).ingest_provider_event(_profile(), _text_event())
    assert ambiguous.context_commands == []

    result = await CommunicationIngressService(
        ambiguous, approval_grants=approval_grants, always_allow=None
    ).ingest(
        normalize_im_event(_profile(), _text_event(), occurred_at=OccurredAt(10.0))
    )
    assert result.route_count == 2
    assert result.submitted_effect_count == 0
    assert result.endpoint_id == _session_endpoint()


@pytest.mark.anyio
async def test_self_control_and_disallowed_ingress_is_dropped_with_a_reason() -> None:
    runtime = _bound_runtime()
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    self_authored = _text_event(text="agent echo", message_id="self-1").model_copy(
        update={"role": _agent_role()}
    )
    control_command = _text_event(text="/stop", message_id="control-1")

    await service.ingest_provider_event(_profile(), self_authored)
    await service.ingest_provider_event(_profile(), control_command)

    assert runtime.context_commands == []


def _agent_role() -> object:
    return IMRole.AGENT


@pytest.mark.anyio
async def test_rebound_membership_sends_future_ingress_only_to_the_new_owner() -> None:
    endpoint_id = _session_endpoint()
    runtime = _GatewayRuntime(
        contexts={
            _CONTEXT: _context_state(
                _CONTEXT, _bound_communication(endpoint_id=endpoint_id)
            ),
            _OTHER_CONTEXT: _context_state(
                _OTHER_CONTEXT,
                _bound_communication(
                    context_id=_OTHER_CONTEXT,
                    channel_id=ChannelId("channel-2"),
                ),
            ),
        }
    )
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )

    await service.ingest_provider_event(_profile(), _text_event(message_id="first"))
    assert [context_id for context_id, _ in runtime.context_commands] == [_CONTEXT]

    stale = runtime.contexts[_CONTEXT]
    runtime.contexts[_CONTEXT] = stale.model_copy(
        update={
            "communication": reduce_communication(
                stale.communication,
                _runtime_message(
                    "rebind-remove",
                    MEMBER_REMOVED,
                    MemberRemoved(channel_id=_CHANNEL, endpoint_id=endpoint_id),
                    9.0,
                ),
            )
        }
    )
    new_owner = runtime.contexts[_OTHER_CONTEXT]
    runtime.contexts[_OTHER_CONTEXT] = new_owner.model_copy(
        update={
            "communication": _with_im_member(
                new_owner.communication,
                context_id=_OTHER_CONTEXT,
                endpoint_id=endpoint_id,
                channel_id=ChannelId("channel-2"),
                at=9.1,
            )
        }
    )

    await service.ingest_provider_event(_profile(), _text_event(message_id="second"))

    assert [context_id for context_id, _ in runtime.context_commands] == [
        _CONTEXT,
        _OTHER_CONTEXT,
    ]
    assert _posted(runtime, 1).channel_id == ChannelId("channel-2")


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
async def test_typing_starts_only_after_accepted_delivery() -> None:
    runtime = _bound_runtime()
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

    assert len(runtime.context_commands) == 1
    assert adapter.typing_chats == [_CHAT]


# --- GATEWAY-SALVAGE-006: interaction postback and pending state ---------


def _with_interaction_request(
    state: CommunicationState,
    *,
    request_id: str,
    request: InteractionRequest,
    channel_id: ChannelId = _CHANNEL,
    at: float = 1.0,
) -> CommunicationState:
    return reduce_communication(
        state,
        _runtime_message(
            request_id,
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=channel_id,
                sender_endpoint_id=context_endpoint_id(_CONTEXT),
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=_CONTEXT,
                    run_id=_RUN,
                    request=request,
                ),
                attachments=(),
            ),
            at,
        ),
    )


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
async def test_form_and_approval_responses_preserve_request_identity_and_fields() -> (
    None
):
    state = _with_interaction_request(
        _bound_communication(endpoint_id=_session_endpoint()),
        request_id="approval-request",
        request=_INTERACTION_REQUEST.validate_python(_approval_request()),
    )
    state = _with_interaction_request(
        state,
        request_id="form-request",
        request=_INTERACTION_REQUEST.validate_python(_collect_input_request()),
        at=1.5,
    )
    runtime = _GatewayRuntime(contexts={_CONTEXT: _context_state(_CONTEXT, state)})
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

    approval_reply = _posted(runtime, 0)
    form_reply = _posted(runtime, 1)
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
async def test_provider_callback_resolves_only_an_explicit_request_reference() -> None:
    state = _with_interaction_request(
        _bound_communication(endpoint_id=_session_endpoint()),
        request_id="approval-request",
        request=_INTERACTION_REQUEST.validate_python(_approval_request()),
    )
    runtime = _GatewayRuntime(contexts={_CONTEXT: _context_state(_CONTEXT, state)})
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

    assert runtime.context_commands == []

    await service.ingest_provider_event(
        _profile(),
        _postback_event(
            request_id="approval-request",
            response=_approve(),
            message_id="callback-ok",
        ),
    )
    assert _posted(runtime, 0).reply_to == MessageId("approval-request")


def test_pending_interaction_selection_is_fifo_within_one_session_scope() -> None:
    main_endpoint = _session_endpoint()
    backup_endpoint = _session_endpoint(connection="backup")
    state = _bound_communication(endpoint_id=main_endpoint)
    state = _with_context_owned_channel(
        state, channel_id=ChannelId("channel-backup"), at=2.0
    )
    state = _with_im_member(
        state,
        endpoint_id=backup_endpoint,
        channel_id=ChannelId("channel-backup"),
        at=2.2,
    )
    state = _with_interaction_request(
        state,
        request_id="request-old",
        request=_INTERACTION_REQUEST.validate_python(_approval_request()),
        at=3.0,
    )
    state = _with_interaction_request(
        state,
        request_id="request-new",
        request=_INTERACTION_REQUEST.validate_python(_collect_input_request()),
        at=3.5,
    )

    selected = pending_attention(state, main_endpoint)
    assert selected is not None
    assert selected.message_id == MessageId("request-old")
    assert pending_attention(state, backup_endpoint) is None


@pytest.mark.anyio
async def test_mismatched_missing_and_resolved_responses_are_refused() -> None:
    state = _with_interaction_request(
        _bound_communication(endpoint_id=_session_endpoint()),
        request_id="approval-request",
        request=_INTERACTION_REQUEST.validate_python(_approval_request()),
    )
    runtime = _GatewayRuntime(contexts={_CONTEXT: _context_state(_CONTEXT, state)})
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
    assert (
        pending_attention(runtime.contexts[_CONTEXT].communication, _session_endpoint())
        is None
    )

    with pytest.raises(InboundEventRefused) as resolved:
        await service.ingest_provider_event(
            _profile(),
            _postback_event(
                request_id="approval-request",
                response=_approve(),
                message_id="callback-2",
            ),
        )
    assert len(runtime.context_commands) == 1
    assert [refused.value.kind for refused in (mismatched, missing, resolved)] == [
        InboundEventRefusalKind.CONTEXT_REFUSED,
        InboundEventRefusalKind.UNKNOWN_REQUEST,
        InboundEventRefusalKind.CONTEXT_REFUSED,
    ]
    assert isinstance(mismatched.value.__cause__, CommunicationTransitionError)


@pytest.mark.anyio
async def test_unreferenced_plain_text_remains_ordinary_inbound_content() -> None:
    state = _with_interaction_request(
        _bound_communication(endpoint_id=_session_endpoint()),
        request_id="approval-request",
        request=_INTERACTION_REQUEST.validate_python(_approval_request()),
    )
    runtime = _GatewayRuntime(contexts={_CONTEXT: _context_state(_CONTEXT, state)})

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(
        _profile(), _text_event(text="just chatting", message_id="plain-1")
    )

    posted = _posted(runtime, 0)
    assert isinstance(posted.content, TextMessageContent)
    assert posted.content.text == "just chatting"
    assert posted.reply_to is None
    pending = pending_attention(
        runtime.contexts[_CONTEXT].communication, _session_endpoint()
    )
    assert pending is not None
    assert pending.message_id == MessageId("approval-request")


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
async def test_host_consumes_connections_only_through_the_public_adapter_port() -> None:
    runtime = _bound_runtime()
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
        for item in runtime.contexts[_CONTEXT].communication.all_messages()
        if isinstance(item.content, TextMessageContent)
    )
    assert texts == ("one", "two")
    assert adapter.disconnect_count == 1


pytestmark = pytest.mark.contract_family("runtime.gateway")
